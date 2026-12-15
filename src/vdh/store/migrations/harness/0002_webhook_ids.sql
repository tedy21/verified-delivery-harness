-- Accepted Standard Webhooks message ids (official: reject a repeated webhook-id).
-- received_at is Unix seconds; rows older than 2 x the 300 s tolerance are pruned.
CREATE TABLE webhook_ids (
    webhook_id  TEXT PRIMARY KEY,
    received_at INTEGER NOT NULL
);
CREATE INDEX webhook_ids_received ON webhook_ids(received_at);
