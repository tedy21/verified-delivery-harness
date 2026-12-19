# Verified Delivery Harness

A delivery harness for TRP2 Week 2: it takes a client's request from conversation to a released,
checked app, and serves that app's live traffic through a front door that implements Sim Hours
Factory contract v1.

**Status (19 Dec 2026).** The Halden Trail reference run scored 98/100 on Sim Hours (Run 5); that app was written by hand. Larkspur Pantry, also a hand-written app, scored 96 in its best run (01a28ec1); earlier runs scored 86, then 61 and 80 during outages ([why](checks/larkspur/results/run-comparison.md)). The pipeline for unfamiliar clients (discovery, mold, build, examiner, gate, push, switch) is built and tested against mock worlds with a scripted model. It has not yet built anything with a real model, for a real client or in a real GitHub repository. [CLAIMS.md](CLAIMS.md) says what is verified and what is not; [DESIGN.md](DESIGN.md) says how it works.

## How to start

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/).

```bash
uv sync                  # install
cp .env.example .env     # optional; every setting has a safe default
make test                # the whole test suite, offline
uv run vdh check-config  # print the loaded settings (secrets shown only as [SET])
uv run vdh init-db       # create or migrate the harness database under $VDH_HOME
```

Serve the front door (POST `/mcp`, GET `/health`) on `$PORT`:

```bash
VDH_REGISTRATION_SECRET=whsec_... uv run vdh serve
uv run python -m mocks.simhours_driver --url http://127.0.0.1:8080/mcp --secret whsec_...   # local mock check
```

Incoming calls are verified as [Standard Webhooks](https://www.standardwebhooks.com/) (`webhook-id`, `webhook-timestamp`, `webhook-signature`) with the `whsec_` registration secret; a repeated `webhook-id` or a timestamp more than 300 s off is rejected. `VDH_HMAC_MODE=enforce` is the default; `log` is for diagnosis only.

## Running it for Sim Hours

```bash
uv run vdh relay                                   # no public address needed; needs VDH_RELAY_KEY
docker build -t vdh . && docker run -p 8080:8080 -e VDH_REGISTRATION_SECRET=whsec_... vdh   # the sandbox image
uv run vdh builder <product> -- <command>          # a builder in a sandbox without the checks; needs bubblewrap
touch "$VDH_HOME/KILL"                             # kill switch: no model call is made while this file exists
```

Set `VDH_DELIVER_DEADLINE_S` to the scenario's deadline (60 s unless it says otherwise; Halden Trail's is 120 s).

## Registered coding harnesses and models

- **Coding harnesses: none registered.** `describe` reports an empty list. The pipeline calls models directly and no coding agent writes product code; the model writes the mold and its program (see DESIGN.md).
- **Models: none fixed, and `describe` reports an empty list.** Each role (builder, examiner, runtime) uses `VDH_<ROLE>_MODEL` when set. Otherwise the harness chooses from the models the order or its gateway lists, and the choice is in the log and `ledger/model_calls.jsonl`. No scored run has used a model.

## Layout

```
src/vdh/config.py              settings from environment variables (PORT, SIMHOURS_*, VDH_*)
src/vdh/logs.py                JSON logging with a secret redactor
src/vdh/store/db.py            SQLite (WAL, synchronous=FULL) and migrations
src/vdh/store/migrations/      harness and product schemas
src/vdh/ledger/                append-only JSONL evidence ledger and its record schemas
src/vdh/traffic/delivery_store.py   request_id idempotency for deliver
src/vdh/traffic/deliver.py     the deliver tool: dedupe, deadline budget, version attribution
src/vdh/frontdoor/             MCP server (four tools), Standard Webhooks middleware, contract shapes
src/vdh/orders/service.py      submit_order / order_status
src/vdh/mold/                   versioned mold: schema, validator, diff, immutable version store
src/vdh/world/client.py        outbound MCP client to a world: tools/list catalog, Bearer token, retry classes
src/vdh/pipeline/              generic pipeline (discovery, builder, release) and the Halden reference
src/vdh/examiner/, release/    checks, gate, product repository, GitHub App, version switch
src/vdh/models/gateway.py      metered model calls, budget, kill switch
src/vdh/apps/                  generic runtime and decision engine; the hand-written Halden desk
conversations/*/mold/          each product's mold, beside the answers it came from
TRACE.md                       every release from order to deliveries, issues and repository creation code; rules from the person's words to the check; the allergen default apart from the rule it is not backed by; one check, what it covers and misses
CLAIMS.md RELEASES.md RESULTS.md ledger/ conversations/ deliveries/ products/   submission evidence (products/: git bundles)
evidence/                      Sim Hours grade records (excerpts of the debriefs)
checks/larkspur/               Larkspur's checks, examiner, planted bugs, results and start kit
mocks/simhours_driver.py       a MOCK of the Sim Hours caller, for local tests only
mocks/fake_world.py            a MOCK world with fault injection, for local tests only
tests/unit, tests/failure      unit and crash tests (`pytest -m unit`)
tests/integration              against our own mocks only (`pytest -m mock_integration`)
```

## Credits and reused code

| Component | Source | License | Our own parts |
|---|---|---|---|
| Pydantic, pydantic-settings | pydantic.dev | MIT | — |
| pytest, pytest-asyncio | pytest.org | MIT / Apache-2.0 | — |
| MCP Python SDK (`mcp` 1.x) | modelcontextprotocol.io | MIT | — |
| `standardwebhooks` (signature verification) | standardwebhooks.com | MIT | the webhook-id ledger and middleware around it are ours |
| `jsonschema` (argument checks against the world's schemas) | python-jsonschema | MIT | — |
| PyJWT (`pyjwt[crypto]`, GitHub App sign-in) | github.com/jpadilla/pyjwt | MIT | — |
| Starlette, Uvicorn, HTTPX | encode.io | BSD-3-Clause | — |
| SQLite (Python stdlib `sqlite3`) | sqlite.org | public domain | — |

Everything under `src/vdh/`, `mocks/` and `tests/` was written for this project.
Published techniques the design follows:
idempotency keys (IETF Idempotency-Key draft), switching between kept versions, after blue-green release (Fowler 2010; here inside one process), holdout checks
(McCarthy 2026), mutation testing (DeMillo et al. 1978).
