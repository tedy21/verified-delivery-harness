-- Harness database (plan C.2 #19, G.3). One per harness process home.
-- Money is stored as TEXT (Decimal string), never REAL.

CREATE TABLE orders (
    order_id      TEXT PRIMARY KEY,
    run_id        TEXT,
    kind          TEXT NOT NULL CHECK (kind IN ('new_product', 'change')),
    product_id    TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (state IN ('queued','discovering','building','testing','deploying','live','failed')),
    stage         TEXT,
    note          TEXT,
    request_json  TEXT NOT NULL,          -- secrets (tokens) are stored separately, never here
    accepted_json TEXT NOT NULL,          -- the first submit_order answer, returned on repeats
    release_json  TEXT,
    virtual_now   TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE products (
    product_id  TEXT PRIMARY KEY,
    client_name TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE versions (
    product_id TEXT NOT NULL REFERENCES products(product_id),
    version    TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    order_id   TEXT,
    port       INTEGER,
    state      TEXT NOT NULL CHECK (state IN ('starting','healthy','live','draining','stopped','failed')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (product_id, version)
);

CREATE TABLE live_pointer (
    product_id TEXT PRIMARY KEY REFERENCES products(product_id),
    version    TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    switched_at TEXT NOT NULL
);

-- Contract: "The same request_id twice returns the first result and changes nothing."
CREATE TABLE deliveries (
    product_id        TEXT NOT NULL,
    request_id        TEXT NOT NULL,
    kind              TEXT,
    payload_sha256    TEXT NOT NULL,
    state             TEXT NOT NULL CHECK (state IN ('in_flight','done')),
    result_json       TEXT,
    served_by_version TEXT,
    served_by_commit  TEXT,
    virtual_now       TEXT,
    received_at       TEXT NOT NULL,
    answered_at       TEXT,
    attempts          INTEGER NOT NULL DEFAULT 1,
    payload_mismatch  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (product_id, request_id),
    CHECK ((state = 'done') = (result_json IS NOT NULL))
);
CREATE INDEX deliveries_in_flight ON deliveries(state) WHERE state = 'in_flight';

CREATE TABLE releases (
    product_id  TEXT NOT NULL,
    version     TEXT NOT NULL,
    commit_sha  TEXT NOT NULL,
    order_id    TEXT NOT NULL,
    sim_run_id  TEXT,
    gate_id     TEXT NOT NULL,
    reported    TEXT CHECK (reported IN ('mark_build_complete','report_change_live')),
    reported_at TEXT,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (product_id, version)
);
