-- Keep existing delivery history and import jobs that were pending on the Worker.
ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS next_attempt INTEGER;
ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS attempts INTEGER;
UPDATE slack_delivery SET next_attempt = created + CASE WHEN data->>'delay' = '600' THEN 600 ELSE 0 END,
    attempts = 0 WHERE status IN ('pending', 'queued') AND next_attempt IS NULL;
