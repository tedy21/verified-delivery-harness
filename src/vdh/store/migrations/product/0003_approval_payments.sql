-- Payment after an approval (Run 3 repair, 16 Dec 2026). The decision lives in approvals.state
-- ('approved' = decided, payment pending; 'executed' = paid). This table records failed payment rounds and
-- the hand-off to a person, so a pending payment survives restarts and an escalated one is never paid
-- automatically afterwards (a person may be paying it by hand).
CREATE TABLE approval_payments (
    approval_key  TEXT PRIMARY KEY REFERENCES approvals(approval_key),
    failed_rounds INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    escalated_at  TEXT,
    updated_at    TEXT NOT NULL
);
