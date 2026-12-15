-- Product state database (plan G.3), shared by every version of one product so that
-- exactly-once survives a blue-green switch. Money is TEXT (Decimal string).

CREATE TABLE decisions (
    product_id      TEXT NOT NULL,
    business_id     TEXT NOT NULL,
    fingerprint     TEXT,                -- content fingerprint (plan I-14)
    decision_json   TEXT NOT NULL,
    rule_ids        TEXT NOT NULL,
    ruleset         TEXT,                -- which rule set (effective_from) applied
    mold_version    TEXT,
    app_version     TEXT,
    extraction_hash TEXT,
    created_vt      TEXT,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (product_id, business_id)
);
CREATE UNIQUE INDEX decisions_fingerprint ON decisions(product_id, fingerprint) WHERE fingerprint IS NOT NULL;

-- G.4/G.8: a row is committed as 'planned' before the world call and 'sent' before the network write.
-- 'unknown' = ambiguous outcome that could not be reconciled; never re-sent with a new key.
CREATE TABLE action_journal (
    idem_key      TEXT PRIMARY KEY,
    business_id   TEXT NOT NULL,
    tool          TEXT NOT NULL,
    args_json     TEXT NOT NULL,
    amount        TEXT,
    state         TEXT NOT NULL CHECK (state IN ('planned','sent','confirmed','failed_final','unknown')),
    approval_key  TEXT,
    response_json TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT NOT NULL
);
CREATE INDEX action_journal_open ON action_journal(state) WHERE state IN ('planned','sent');

CREATE TABLE approvals (
    approval_key        TEXT PRIMARY KEY,
    world_approval_id   TEXT UNIQUE,
    business_id         TEXT NOT NULL,
    frozen_actions_json TEXT NOT NULL,
    amount              TEXT NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ('requested','approved','rejected','executed','conflict')),
    requested_vt        TEXT,
    decided_event_id    TEXT,
    updated_at          TEXT NOT NULL
);

CREATE TABLE events_seen (
    event_id    TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    received_at TEXT NOT NULL
);

CREATE TABLE extraction_cache (
    content_hash TEXT NOT NULL,
    model        TEXT NOT NULL,
    facts_json   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (content_hash, model)
);
