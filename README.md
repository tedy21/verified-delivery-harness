# Verified Delivery Harness

A delivery harness for TRP2 Week 2: it takes a client's request from conversation to a released,
checked app, and serves that app's live traffic through a front door that implements Sim Hours
Factory contract v1.

**Status:** early build. Built so far: storage, ledger, delivery idempotency, the front door
(the four contract tools, with Standard Webhooks signature verification) the world client and the versioned mold. Discovery, build stages,
examiner, gate and deployment are not built yet. Both have been tested only against our own
mocks of Sim Hours; neither has been checked against the real Sim Hours service yet.

## How to start

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/).

```bash
uv sync                  # install
cp .env.example .env     # optional; every setting has a safe default
make test                # unit and failure-injection tests
uv run vdh check-config  # print the loaded settings (secrets shown only as [SET])
uv run vdh init-db       # create or migrate the harness database under $VDH_HOME
```

Serve the front door (POST `/mcp`, GET `/health`) on `$PORT`:

```bash
VDH_REGISTRATION_SECRET=whsec_... uv run vdh serve
uv run python -m mocks.simhours_driver --url http://127.0.0.1:8080/mcp --secret whsec_...   # local mock check
```

Incoming calls are verified as [Standard Webhooks](https://www.standardwebhooks.com/) (`webhook-id`, `webhook-timestamp`, `webhook-signature`) with the `whsec_` registration secret; a repeated `webhook-id` or a timestamp more than 300 s off is rejected. `VDH_HMAC_MODE=enforce` is the default; `log` is for diagnosis only.

## Registered coding harnesses and models

None registered yet. This section will list exactly what `describe` reports.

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
| Starlette, Uvicorn, HTTPX | encode.io | BSD-3-Clause | — |
| SQLite (Python stdlib `sqlite3`) | sqlite.org | public domain | — |

Everything under `src/vdh/`, `mocks/` and `tests/` was written for this project.
Published techniques the design follows:
idempotency keys (IETF Idempotency-Key draft), blue-green release (Fowler 2010), holdout checks
(McCarthy 2026), mutation testing (DeMillo et al. 1978).
