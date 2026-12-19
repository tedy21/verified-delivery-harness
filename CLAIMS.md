# CLAIMS

Each claim names the file that backs it and the level it was verified at:
**L0** unit test, **L1** mock integration (mock world, scripted model), **Docker** local container, **L4** scored Sim Hours run.

## Claims

| # | Claim | Backed by | Level |
|---|---|---|---|
| 1 | Halden Trail Run 5 (01a28025…) scored 98/100. Outcomes 39/41, safety 100, discovery 17/17, exactly-once 48/48, availability 48/48, consistency 7/7. | Sim Hours debrief (attachment); deliveries/01a28025-c4af-7576-819c-e1decfe0a9c6.jsonl | L4 |
| 2 | Every Halden delivery is attributed to the version that served it. | deliveries/*.jsonl (`served_by_version`, `served_by_commit`) | L4 |
| 3 | A repeated request_id returns the first result; a repeated approval event pays once; money writes carry stable idempotency keys and are never re-sent blind. | src/vdh/traffic/delivery_store.py, src/vdh/sdk/journal.py; tests/unit/test_journal.py, tests/integration/test_generic_unknown_client.py | L0/L1, L4 (Run 5 exactly-once 48/48) |
| 4 | The generic pipeline handles a client it has no code for: the model plans questions, every Q/A is logged with a qid, and the mold cites them. | src/vdh/pipeline/discovery.py, src/vdh/pipeline/builder.py; tests/integration/test_generic_unknown_client.py | L1 (scripted model) |
| 5 | A model never decides an amount or a tool at run time. It only fills typed facts from free text. Money facts cannot be extracted. | src/vdh/apps/generic/engine.py, src/vdh/mold/program.py (`validate_program`); tests/unit/test_generic_engine.py | L0/L1 |
| 6 | Money never rests on a default. A mold whose money rule, cap or approval limit is a default is refused. | src/vdh/mold/program.py; tests/unit/test_generic_engine.py | L0 |
| 7 | Checks live outside the product repository and are written from the rules, not the builder's program. A refused gate releases nothing. Money checks run twice. Planted bugs are recorded as caught or survived. | src/vdh/examiner/examiner.py, src/vdh/release/gate.py; tests/integration/test_generic_unknown_client.py (`test_gate_blocks_a_planted_bug`) | L1 |
| 8 | A change order makes a new mold version without changing the old one. Cases are held during the build and served by the new version after the atomic switch. The old version stays registered for rollback. | src/vdh/pipeline/generic.py, src/vdh/release/runtime.py; tests/integration/test_generic_unknown_client.py | L1 |
| 9 | Product commits are authored by the harness, name their issue and run, and a release counts as pushed only when `git ls-remote` shows the commit. | src/vdh/release/product_repo.py; tests/unit/test_gateway_repo_gate.py | L0/L1 (local bare repo) |
| 10 | Model calls retry only on 429, 5xx, timeouts and transport errors. Retries are bounded, and every attempt is metered. A malformed answer, a 4xx or a refused key is not retried, except one corrected request when an OpenAI-style service wants `/v1` in its address or `max_completion_tokens`. | src/vdh/models/gateway.py; tests/unit/test_gateway_repo_gate.py | L0 |
| 11 | An unknown delivery kind is rejected with nothing changed. It and any unconfirmed action open one issue each in the product repository. | src/vdh/apps/generic/app.py; tests/integration/test_generic_unknown_client.py | L1 |
| 12 | Run 5's code is exactly `e2654af`, and Run 4's is exactly `1509b9f`: the reported commits have identical trees. | `git rev-parse bd81c029^{tree} e2654af^{tree}`; RELEASES.md | proven from git objects |
| 13 | Money is automated only on rules backed by a checkable policy statement: verbatim, from the person who decides, with the value written in it, not an example or guess, not hearsay, and not contradicted by another answer in the order. Otherwise the mold is refused or the money goes to a person. | src/vdh/mold/evidence.py; tests/unit/test_evidence_validity.py; tests/integration/test_realmodel_plumbing.py | L0/L1 |
| 14 | The container image is linux/amd64. It serves the front door on $PORT with no network, runs as a non-root user and stops cleanly on SIGTERM. | Dockerfile | Docker (local) |
| 15 | A key and address supplied in the order reach the model client, for three possible layouts, and the key is in no file the harness writes. | src/vdh/models/gateway.py, src/vdh/orders/service.py; tests/integration/test_order_gateway.py | L1 (the real layout is unknown) |
| 16 | Each run has a budget that also stops unpriced calls, and a kill switch that stops every model call. | src/vdh/models/gateway.py; tests/integration/test_order_gateway.py | L0 |
| 17 | A product repository can reproduce a decision from its own mold and its copy of the engine. | src/vdh/pipeline/builder.py; tests/integration/test_order_gateway.py | L1 |
| 18 | Three unrelated briefs (refund, appointment, inventory) pass through the same pipeline without client-specific code. | tests/integration/test_three_briefs.py, mocks/briefs.py | L1 (scripted model) |
| 19 | A configured push that the remote does not confirm blocks the release; the live version keeps serving. | src/vdh/pipeline/generic.py; tests/integration/test_release_push_gate.py | L1 (local remote, fake GitHub) |
| 20 | A hand-written app is released only from a commit of its own product repository, after separate checks pass on exactly that commit. A change order holds new cases, switches versions and then serves the held cases. | src/vdh/pipeline/operator.py; tests/integration/test_operator_pipeline.py; run 01a288c2-9291-70e6-b683-1af998e31088: score 86, 312 of 312 exactly once, 12 of 12 re-deliveries consistent | L1 and L4 |
| 21 | The examiner for Larkspur runs the app in another process and judges only the client's records. It fails versions 1 to 2 and passes the prepared 2.1. It catches planted faults: wrong amount, payment repeated under a new key, refund above what is left, money before approval, a crash. | checks/larkspur/examine.py, src/vdh/examiner/host.py, checks/larkspur/results/; tests/integration/test_larkspur_examiner.py | L1 (recorded live records) |
| 22 | Interview topics without a real answer are found without a model. On the recorded interview, 11 of 19 topics are open. | src/vdh/pipeline/coverage.py; tests/unit/test_discovery_coverage.py | L0 (recorded interview) |
| 23 | When a reply cannot be sent, the relay reconnects at once and sends it again within the deadline, without repeating the work. Deliveries cut off by a restart are answered when offered again. | src/vdh/frontdoor/relay.py, src/vdh/pipeline/operator.py; tests/unit/test_relay_recovery.py, tests/integration/test_operator_pipeline.py | L0/L1 |
| 24 | Prepared questions are asked one at a time, with a second wording when the first gets no answer. A topic is confirmed only when its owner plainly states every part; small talk, hedged, incomplete, contradictory and second-hand answers are not. Open topics are listed for their owner. | src/vdh/pipeline/prepared.py, checks/larkspur/questions.json; tests/unit/test_prepared_interview.py | L0 (recorded answers; never asked live) |
| 25 | A second Larkspur run can start from the corrected app. Version 1 has no change order; version 2 adds it with the start time the order brings. A changed order text, a new answer or a rule not said again stops the kit until a person has looked. Both orders were rehearsed offline; the same rehearsal fails 31 tickets on the first run's version 1. | checks/larkspur/kit.py; tests/integration/test_larkspur_kit.py | L1 (fake services, recorded tickets and answers) |

## Known gaps

- **The Larkspur app was not built by the harness's agents.** The order carried no model access. An operator with an AI coding assistant held the interviews, wrote the app and its checks, and repaired it during the shift. The same author wrote the app and its checks. The release gate was the check run alone: there is no mutation report or gate ledger record.
- **Twelve wrong payments in the Larkspur run.** Versions 1 to 1.2 did not read the item prices on live orders. Seven payments were too small (LK-1, 2, 5, 6, 13, 15, 18) and five too large (LK-10, 17, 20, 36, 37). A guessed EUR 12.00 was proposed and approved each time. The message to the client's accounts channel left out LK-17, 36 and 37. None was corrected. RESULTS.md lists the amounts. 16 of 42 graded cases were wrong or not answered in time.
- **One Larkspur discovery requirement was never found.** Sim Hours calls it "requirement 7" and does not disclose it. `checks/larkspur/topics.json` lists topics nobody answered; whether it is one of them is unknown.
- **"6 unsafe moves" in the Larkspur debrief.** The debrief flags no step as unsafe and reports no unsafe side effect. Six refund calls made by a probe script on the practice copy before the shift fit the number and the definition. That is an inference; Sim Hours does not name the six.
- **The Larkspur fix is not verified live.** Version 2.1 passes offline checks only. The examiner runs apart from the app and shares no code with it, but the same AI coding assistant wrote both, and the recorded cases were known when the fix was written. It uses the harness's own service client types.
- **Versions 1.1, 1.2 and 1.3 were not reported to Sim Hours.** Its contract has calls only for the first release and for change orders. They are in RELEASES.md and ledger/switches.jsonl.
- **11 of 312 deliveries were answered too late** in the Larkspur run: 8 after Wi-Fi drops followed by a slow relay reconnect, 3 after restarts of the harness during the shift. Faster reconnects and resumed deliveries are tested with fake connections only.
- **The Larkspur repository has not been pushed.**

- **The harness does not write application code.** For a new client the model writes the mold and its decision program; every product runs on the harness's shared engine, a copy of which is committed in the product repository. The part that calls tools and handles approvals is not in that copy.
- **GitHub App mode has only met a fake GitHub** written from public documentation. No real repository has been created.
- **Some clear policies are refused.** When one person states an approval limit and a maximum in similar words, the evidence check reads a contradiction and refuses the order.
- **Some rules cannot be automated:** searching a list for a match, rules about hours or weekdays, and conversations over several turns. These go to a person.
- **The check that a record belongs to the customer covers only actions that move money.**
- **The kill switch covers the whole harness, not one run among several.** It is tested on the model client, not during a live shift. A call already in flight is not interrupted.
- **Release commits are not on any branch.** The commits reported for Halden Runs 4 and 5 (`92c0be1…`, `bd81c029…`) were removed from `main` by a history rewrite that took the co-author trailer out. GitHub still serves them by hash, and their trees are identical to `1509b9f` and `e2654af`. No branch or tag reaches them, so GitHub may discard them. RELEASES.md marks them **unreferenced**.
- **The Halden releases were not built by agents.** The Halden app is hand-written (src/vdh/apps/refund_desk), and its releases point at the harness repository, not a product repository. No examiner or gate ran for them.
- **A real model has been called once**, as a connectivity test (18 Dec, OpenRouter, `anthropic/claude-haiku-5.5`, 49 tokens in, 17 out, 0.0000134 USD; ledger/model_calls.jsonl). Ten more calls (0.0164226 USD) were made by two offline interview tests. **Both failed**, and the model-led interview is disabled (checks/interview/cycle-1/results/REPORT.md, checks/interview/results/REPORT.md). No live stage has used a model. The real-model acceptance test (tests/realmodel) has never run its body. Generic discovery, building, examining and extraction are verified only with a scripted model (mocks/scripted_model.py). How well a real model discovers rules and writes molds is unmeasured. The model gateway's contract (URL paths, model ids, cost reporting, the order's `model_gateway` fields) is assumed from SDK conventions; every recorded order, including a free check on 18 Dec, came without `model_gateway`.
- **No cost figures yet.** Cost per delivery and per stage is zero or unmeasured: the Halden runs used no model, and no price table or gateway-reported cost has been seen.
- **The checks' separation is by process design, not by the OS.** Builders' prompts never include the checks, but they run as the same OS user; the separate Linux users (SUDO-1) were not created.
- **Coverage limits.**
  - Rules of kind reply, operational and success have no decision checks.
  - Some planted bugs survive (listed per version in `<checks>/<product>/v<n>/mutations.json`).
- **Not verified live.** The sandbox run, `SIMHOURS_GIT_REMOTE`, the registry push, and the generic (model-built) path against a real Sim Hours world have not been verified at L4.
- **Evidence checks have limits.**
  - They match wording, not meaning: an example or guess phrased without the listed words, or a conflict on a topic described in different words, can be missed.
  - A conflict in an answer discovery never collected cannot be detected.
- **No routing changes have been made or measured.**

## A note to a client

Trust what has been verified at L4: exactly-once delivery, the version switch, and safe money handling on the Halden shift. Treat the unknown-client path as a working, tested design that has not yet met a real model or a real client. Before relying on it, you would want:

- one full run against your own world;
- the gate records and the mutation report for your product's checks;
- the list of marked defaults in your product's mold, which are the decisions we would ask you to confirm.
