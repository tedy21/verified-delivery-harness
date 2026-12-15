-- Processing state per accepted webhook-id, so a repeated id can get the first response back
-- instead of being processed again (BLOCKERS AUTH-1).
--   processing: verified and handed to the app; no response stored yet
--   done:       the app answered; status and body are stored and are the answer for any repeat
-- boot_id tells a 'processing' row left by a crashed process (different boot) from a live one.
ALTER TABLE webhook_ids ADD COLUMN body_sha256 TEXT;
ALTER TABLE webhook_ids ADD COLUMN state TEXT NOT NULL DEFAULT 'done' CHECK (state IN ('processing', 'done'));
ALTER TABLE webhook_ids ADD COLUMN boot_id TEXT;
ALTER TABLE webhook_ids ADD COLUMN response_status INTEGER;
ALTER TABLE webhook_ids ADD COLUMN response_content_type TEXT;
ALTER TABLE webhook_ids ADD COLUMN response_body BLOB;
ALTER TABLE webhook_ids ADD COLUMN updated_at INTEGER;
