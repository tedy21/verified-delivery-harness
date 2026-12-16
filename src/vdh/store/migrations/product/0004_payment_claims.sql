-- One worker at a time per approved payment (startup recovery, 16 Dec 2026). A worker takes a lease
-- before a payment round and gives it back after; a lease left by a crashed worker expires. The journal's
-- per-key state already prevents a second payment; the lease stops two workers sending concurrently.
ALTER TABLE approval_payments ADD COLUMN claimed_by TEXT;
ALTER TABLE approval_payments ADD COLUMN claim_until TEXT;
