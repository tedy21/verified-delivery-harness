# DESIGN

The Verified Delivery Harness turns a client's order into a released, checked, running app, and keeps it serving through change. This page describes the code as it is.

The default runner is `pipeline/generic.py` (Option A). The hand-written Halden refund desk (`pipeline/halden.py`, `apps/refund_desk/`) is kept as a reference and regression fixture, selected with `VDH_PIPELINE=halden`. `VDH_PIPELINE=operator` (`pipeline/operator.py`) releases an app that a person wrote in its own product repository, for orders without model access; Larkspur was served this way.

## Front door

There is one process. `frontdoor/server.py` serves Factory contract v1 (`describe`, `submit_order`, `order_status`, `deliver`) over MCP on `$PORT`. Every call is checked against the registration secret: Bearer token plus HMAC, with a freshness window.

- `submit_order` stores the order once per `order_id` and runs the pipeline in the background. World tokens stay in memory, unless `VDH_KEEP_RUN_SECRETS` is on (the Larkspur start script turns it on): then they are also kept in files only the user can read, so that a restart can go on with an open run.
- `deliver` stores the first answer for each `request_id` and returns it for any repeat (`traffic/delivery_store.py`).
- `frontdoor/relay.py` offers the same front door over the Sim Hours relay, for machines without a public address. A reply without an answer is sent again beside the first one; a slow poll or reply does not close the connection; 429, 502 and 503 are repeated with growing random waits. A delivery that comes after its deadline is answered `rejected` and worked afterwards.
- `frontdoor/run_watch.py` stops the relay when its run is over: every token has expired or was refused.

## Discovery, and recording questions and answers

`pipeline/discovery.py` gives the builder model the order's request, the world's `view` and the tool list. The model plans questions; the harness asks them with `ask_person`.

- A question to a person not named in `view` is dropped. Questions are cut to 500 characters, and an order may ask at most 60.
- Each answer is appended to the `conversations` ledger and to `conversations/<order>.jsonl`. A record holds a stable qid (`<order>-q<n>`), the person, the question, the answer, `asked_at`, `answered_at` and the virtual time.
- The model reads the transcript and plans follow-ups for gaps and contradictions, in up to three rounds.
- A change order runs one shorter round, which confirms what changes and from when.

## Mold, program and provenance

A mold (`mold/schema.py`) holds the rules people stated, the delivery kinds, the services and a **program** (`mold/program.py`).

**Provenance.** Every rule, delivery kind and service is a `Decided`: it either cites the qids that established it, or is a marked default with a `default_reason`. Every rule also carries a `reason`, and the program's `rule_basis` marks each rule confirmed, inferred or default.

The source is kept for each decision, not for each field: a rule cites its answers once, for its text and all its parameters together. A change order's own text cannot be cited, because a source must be a question id; rules taken from it are marked default, with that as the reason. TRACE.md ("What a mold's sources prove") counts cited and default decisions for the best Larkspur run. The hand-written apps' molds have no program, so the validation of programs below does not apply to them.

**What the program contains.** The program is data, not code:
- *facts*: read from the payload, from read-only lookups, derived by arithmetic, or extracted from free text;
- *ordered decision rows*: conditions leading to an outcome, each naming the mold rules it implements;
- *outcomes*;
- *actions*: tool calls built from templates;
- *an approval route*.

**Validation, all without a model** (`mold/validator.py`, `validate_program`):
- every cited qid exists in the logged conversation;
- every tool exists in the world's `tools/list`, and writes take idempotency keys;
- money is never extracted from text, and every money action has a cap;
- money above the approval limit has an approval route;
- **no amount, cap or limit rests on a default**;
- no two rows with the same conditions decide differently;
- every money-, hand-off- or identification-shaping rule is implemented or explicitly marked `not_automated`;
- **evidence validity** (`mold/evidence.py`): every rule money depends on needs a verbatim quote, checked against the logged answer and its speaker. The quote must:
  - state the rule's values;
  - not be an example, guess or suggestion;
  - not come from someone who disclaims authority;
  - not be a second-hand report of another person's rule.

  No other answer in the same order may give a different amount or percentage on the same topic, whether or not the builder cited it. The builder's own labels are not trusted. A rule that fails must be left to a person, or the mold is refused. These checks cover only the answers discovery collected, and they match words, not meaning.

**Versioning.** Versions are immutable. `mold/store.py` writes `v<n>.yaml` atomically, chains each version to its parent's SHA-256 and refuses to replace an existing version.

## Builder and examiner

**Builder** (`pipeline/builder.py`). The builder model writes the mold body and program. The harness validates them and returns the errors for up to three attempts. If the mold is still invalid, nothing is built and the order fails with the reasons.

**Examiner** (`examiner/examiner.py`). The examiner is configured with a separate model id and, by default, a different provider family from the builder. It reads:
- the mold's rules (text, parameters, cited qids);
- the conversation;
- the program's interface: fact names, types and allowed values, and outcome names.

It never reads the builder's rows, amount expressions, caps or actions. It writes cases on both sides of each boundary, with information missing, and with exact money where the rules fix it. A property check written by code is added: with no facts at all, the case goes to a person.

**Running the checks.** Checks run against the registered candidate through `decide_only`, which touches no world, no money and no model. A money check runs twice and must give the same answer both times. The examiner then plants bugs in the candidate's program and records which ones the checks catch, in `mutations.json`:
- each row dropped;
- each row's first condition inverted;
- each amount raised by 10%;
- the approval limit multiplied by 10.

**Where the checks live.** Checks and results are stored under `VDH_CHECKS_DIR` (default `<home>/checks`), outside every product repository. The builder's prompts are built only from the request, the conversation and the tool list. There is no separate checks repository. For Larkspur, the rule coverage, the examiner, the planted mistakes and the results are in `checks/larkspur/` here; the acceptance checks of each release are in `tests/` of its bundle in `products/`. In the generic pipeline this boundary is kept by the code paths: the builder is a model that gets a prompt and no files.

**A builder that works on files** is started with `vdh builder <product> -- <command>` (`release/barrier.py`). bubblewrap gives it an empty file system with the product repository (writable) and the system, the `vdh` package and its Python packages (read only). Checks, keys, ledger and other products are not mounted, so the kernel and not the prompt keeps them away; it needs no root. Each session goes to `ledger/builder_sessions.jsonl` with a fingerprint of the app and a probe that tries every check file from inside and from outside. The gate compares the fingerprint with the released app. This was made on 20 Dec; no scored run used it.

## Release gate

`release/gate.py` refuses a release when:
- the mold has no rules, or no checks ran;
- any checkable rule has no check;
- any check failed;
- a money check ran fewer than twice;
- the commit holds a copy of the checks (the checks are compared line by line with every file);
- `VDH_REQUIRE_BUILDER_SESSION` is on and no sandboxed session left exactly this app;
- the candidate failed its health check, which validates the program against the live tool list.

In the generic pipeline, rules of kind reply, operational and success have no decision checks and are left out; the operator path needs a check for every rule of its mold.

The gate runs nothing itself: it judges results it is given. Its `checks_run` counts executions, so 26 checks run twice are 52. The record holds that number and the failed checks, not the names of the passed ones; for Larkspur those are in `result.txt`, kept under `checks/larkspur/results/gate-runs/`.

Each decision is appended to `<home>/ledger/gate_decisions.jsonl` (of the scored runs, only 01a28e79 and 01a28ec1 have them) with the product, version, commit, rules, failed checks and both models. `require_pass` accepts only a passing decision for that exact product, version and commit. A refusal opens an issue in the product repository, commits it, and releases nothing.

### The gate of a hand-written app

`pipeline/operator.py` uses the same gate. The checks are a separate program, `<checks dir>/<product>/v<n>/acceptance.py`, outside the product repository. Up to 19 Dec a copy was also committed with the product, where a builder could read it; the gate now refuses that. Each run is a process of its own, and gets the files of the named commit, never the working copy.

| Where | What it checks | What it does not |
|---|---|---|
| `acceptance.py`, twice, before each release | the app's behaviour on a fake of the client's services; `coverage.json` ties each rule to a check | real services, load |
| `checks/larkspur/examine.py`, by hand | recorded live tickets, in another process, judged only by what changed in the client's records | cases nobody has seen |
| `checks/larkspur/plant_bugs.py`, by hand | whether the acceptance checks notice 23 planted mistakes | mistakes nobody thought of |
| `Runtime.check_health` | the tools the app needs are offered by the live services | that they answer well |

One rule from the person's words to the check, the gate record and what the check misses: TRACE.md, "One check, the rule it covers, and what it misses".

A release is refused when a check fails in either run, a rule has no check, a named check did not run, the result line is missing or does not add up, or the checks take more than 120 seconds. One assistant wrote the app and its checks, so they are separate programs, not separate minds. The releases of runs 01a288c2 and 01a28df0 were made before the second run, the rule coverage and the gate record existed; those of 01a28e79 and 01a28ec1 went through all three.

## Product repository and traceability

`release/product_repo.py` creates one git repository per product. A commit holds the mold, the cited conversations, `PRODUCT.md`, `app/` and the `issues/` files, which are the record of issues. Every commit must name its issue (`Issue: ISSUE-NNNN`) and its run (`Run:`); a mold commit also carries `Order:`, `Client:`, `Mold-Version:` and `Mold-SHA256:`.

**What "build" means here.** The builder model writes the mold and its program, which hold everything specific to the client. It does not write application code. `app/` is a copy of the harness's shared decision engine with a small command, `app/decide.py`, that reproduces any decision from the committed mold without the harness, a world or a model. The delivery-serving part (tool calls, journal, approvals) runs from the harness and is not in the product repository.

**Who wrote it and who pushed it.** These are two different identities:
- Author and committer are always `vdh-harness <vdh-harness@users.noreply.local>`. The user's git configuration is not read for commits, so a personal name, signing key or hook cannot enter them.
- The push is authenticated by whatever the release record calls `pushed_as`. In GitHub App mode that is the App installation. The App is not the author of the commits, and GitHub does not show them as written by it.

**Pushing.** With `SIMHOURS_GIT_REMOTE` set, a push goes there, either as branch `product/<id>` or as `<remote>/<id>.git` (`VDH_GIT_REMOTE_MODE`). That setting always has priority. It uses the credentials in the URL or the machine's git configuration; a push to github.com that relies on the machine's login is logged as a warning. Without it, the optional GitHub App mode applies (below). Without either, nothing is pushed, and the release notes say the commit is not verified on a remote.

A push counts only when `git ls-remote` shows the exact commit. If a configured remote does not show it, the release is blocked: an issue file is written, nothing is reported as complete, and the live version keeps serving. The blocked mold version stays in the history; the next change takes the next number and is built from the version that is live.

**GitHub App mode** (`release/github_app.py`, off by default):
- One private repository per product, named by the product id: the client's name plus 8 hex digits of a hash of the run and order ids. The same order always gives the same name.
- It looks before it creates, so a retry after a lost answer makes no second repository. An existing repository is refused if it is another owner's, archived, or public when it should be private. Pushes are never forced.
- The push token lasts an hour and is limited to that repository's contents. Git receives it through its environment, not through a URL, an argument or a file, and cannot fall back to a stored login.
- `VDH_GITHUB_ISSUES_MIRROR` copies new issue files to GitHub Issues after a release. A failure is logged, never blocks a release, and is caught up by the next one. Later edits to a file are not synced.

**The release record** (`ledger/releases.jsonl`) names the client, order, run, mold version and hash, commit, author, `pushed_as`, gate id, push result and report call.

**How far this is verified.**

| Part | Implemented | Unit tests | Fake GitHub or local remote | Real GitHub | Live Sim Hours run |
|---|---|---|---|---|---|
| Local repository, trailers, file issues | yes | yes | yes | not applicable | no |
| Push, exact-commit check, blocked release | yes | yes | yes | **no** | no |
| App tokens and repository creation | yes | yes | yes | **no** | no |
| Issue mirror | yes | yes | yes | **no** | no |
| Generic pipeline around them | yes | yes | yes, with a scripted model and mock world | **no** | no |

The fake GitHub (`mocks/fake_github.py`) was written from GitHub's public documentation, so it cannot show that the real service behaves the same way.

**Evidence.** `scripts/gen_evidence.py` builds RELEASES.md, RESULTS.md, `deliveries/`, `ledger/` and `conversations/` from these records only. It flags any release commit that no branch or tag reaches.

## Runtime and deterministic decisions

`apps/generic/app.py` serves one delivery as follows:
1. Find the delivery kind's role: case, approval decision or acknowledge.
2. Claim the case by its business id, so a resent case returns its first stored decision.
3. Read facts from the payload.
4. Ask the runtime model **only** for free-text facts. The text is treated as data; the answer is re-checked by type, an out-of-range value becomes unknown, and the extraction is cached by text, so the same words always give the same facts.
5. Make the read-only lookups, each once the facts it needs are known, so a lookup can use an order number from the message or a result of another lookup. One with an unknown argument is not made.
6. `apps/generic/engine.py` decides, with no I/O and no clock:
   - the first matching row wins;
   - an unknown fact or no matching row goes to a person;
   - an amount above its cap goes to a person;
   - an amount above the approval limit waits for approval.
7. Each decision carries its trace.
8. Run the outcome's actions in order and stop at the first that fails; a person is told what was and was not done.

**Money and approvals.** The model never chooses an amount, an approval or a tool. A mold that moves money on a record found from customer text is refused unless a condition ties that record to the customer. Every world write goes through the journal (`sdk/journal.py`):
- the idempotency key comes from the business id and action;
- the intent is recorded before the call;
- an unknown outcome is reconciled, never re-sent blind;
- money is capped per business id across versions.

An approval is recorded with its exact actions before it is requested. Decision events are de-duplicated by `event_id`, and an approved payment runs once, under a one-worker lease.

**Unknown kinds and failures.** An unknown delivery kind is answered `rejected` with nothing changed. It and any unconfirmed action open one issue each in the product repository.

## Versioning, switch and rollback

`release/runtime.py` keeps every version registered and immutable. The live pointer is one row, switched in one transaction, so a delivery resolves the pointer once and is served wholly by one version. The earlier version stays registered (`draining`), and `rollback` switches back to it. All versions share the product's journal, so exactly-once holds across a switch.

## How a change goes live

1. The old version starts a hold: a case dated after the change is answered `deferred` and stored, with no world write.
2. Discovery confirms the change.
3. The builder writes the next mold version. Each replaced rule becomes a new rule with `supersedes` and `effective_from`; the old rule and its rows stay, so earlier cases keep the earlier rule by case time. (Larkspur's hand-written version 2 reused the ids of two changed rules instead; their old wording is in `v1.yaml`, and `app/policy.json` holds both sets of values with the start time.)
4. The examiner and gate run as for a new product.
5. The new version is pushed, the live pointer is switched, and `report_change_live` is sent.
6. The new version serves the held cases.

A request that arrives during the switch is served by the version it found, to the end. This holds inside one process (`tests/unit/test_release_runtime.py`); it is not a blue-green deployment.

If the change cannot be built or gated, the held cases go to a person with no money moved, and the old version keeps serving.

## When the client's services are slow

`world/pool.py` keeps up to six open connections. Opening one has its own 30 seconds and goes on when its caller has given up. `world/client.py` repeats failed calls with growing random waits, never repeats a payment whose answer was lost except with the same key on services known to honour it, and never uses a refused token again. `world/health.py` reports in the log when half of the recent calls fail.

## Models, cost and the sandbox

`models/gateway.py` calls the Anthropic or OpenAI request format at the addresses in `SIMHOURS_MODEL_*`, or in the order's `model_gateway`. The layout of `model_gateway` is not documented, so it is read by field name, flat or nested; if no address and key are recognised, the field names (never values) are logged and the environment is used. The key stays in memory and is masked everywhere else.

- Models: a configured id, otherwise one the order or gateway lists, chosen by role. The examiner avoids the builder's model when another is offered. No id is invented.

- Retries are bounded, and only for 429, 5xx, timeouts and transport errors.
- Every attempt is metered to `ledger/model_calls.jsonl`. Cost is the gateway's own figure if it gives one, then a configured price table (`VDH_MODEL_PRICES`), otherwise it is recorded as unknown.
- Calls stop at 90% of the run's budget (the order's or `SIMHOURS_BUDGET_USD`, never above `VDH_MAX_BUDGET_USD`, $3 by default). Calls with no known price count at an assumed price (`VDH_GUARD_PRICE`) for this stop only; it is never reported as a cost. With `VDH_REQUIRE_PRICE=true` such a model is not called at all.
- With `VDH_MODEL_WAIT_S` set, a new order with no usable model (or none with a known price) stays open and the settings are reread every 30 seconds, so access can be added without a restart. The spending ceiling cannot be changed this way.
- Kill switch: while `<VDH_HOME>/KILL` exists no model call is made. Live versions keep deciding; facts that need a model go to a person. It covers the whole harness, which serves one open run at a time.
- Each stage's model, tokens, cost and time go to `ledger/stage_runs.jsonl`. No scored run had a model stage. The operator path records its stages since 19 Dec, so the file holds only runs 01a28e79 and 01a28ec1.
- `vdh probe-models` checks the builder, examiner and runtime models one at a time.

The `Dockerfile` builds a linux/amd64 image that serves the front door on `$PORT`, keeps working files in `SIMHOURS_WORKDIR`, runs as a non-root user, and stops on SIGTERM.

## Known limitations

- A real model has been called only in a connectivity test and two offline interview tests, and the gateway's contract (paths, model ids, cost reporting) is assumed from SDK conventions. See CLAIMS.md.
- The barrier between builder and checks holds only for builders started with `vdh builder`; see CLAIMS.md. The generic checks are run in-process.
- The model does not write application code; products share the harness's engine.
- The program cannot search a list for a match, use rules about hours or weekdays, or hold a conversation over several turns. Such cases go to a person.
- Two routing changes were made, both for discovery (RESULTS.md). None is between two models.
