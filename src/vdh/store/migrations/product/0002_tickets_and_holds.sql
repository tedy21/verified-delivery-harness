-- Durable per-ticket outcome and the change-order hold (plan I-11, approved hold).

CREATE TABLE tickets (
    ticket_id     TEXT PRIMARY KEY,
    opened_vt     TEXT,                -- when the ticket was opened (virtual time)
    state         TEXT NOT NULL CHECK (state IN ('processing','deferred','done','with_person','held')),
    outcome_json  TEXT,                -- the decision summary (rules, action, amount)
    ruleset       TEXT,                -- which rule set applied ('base' or a change order id)
    app_version   TEXT,
    updated_at    TEXT NOT NULL
);

-- Active hold: from a change order's acceptance until its version is live.
CREATE TABLE holds (
    change_order_id TEXT PRIMARY KEY,
    effective_vt    TEXT NOT NULL,     -- tickets opened after this follow the change
    state           TEXT NOT NULL CHECK (state IN ('active','released','abandoned')),
    created_at      TEXT NOT NULL,
    released_at     TEXT
);

-- Deliveries answered `deferred` because of a hold; processed under the new rules after the switch.
CREATE TABLE held_deliveries (
    request_id      TEXT PRIMARY KEY,
    change_order_id TEXT NOT NULL,
    kind            TEXT NOT NULL,
    virtual_now     TEXT,
    payload_json    TEXT NOT NULL,
    state           TEXT NOT NULL CHECK (state IN ('held','processed','to_person')),
    received_at     TEXT NOT NULL,
    processed_at    TEXT
);

-- Money cap scope (e.g. an order line): every journalled amount in a scope counts against its cap.
ALTER TABLE action_journal ADD COLUMN cap_scope TEXT;
CREATE INDEX action_journal_cap ON action_journal(cap_scope);
