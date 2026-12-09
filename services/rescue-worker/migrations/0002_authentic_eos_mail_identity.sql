-- Versioned migration for authentic Explorers of Sky 64-bit mail identity.
-- Note: Use scripts/apply_migrations.mjs (npm run d1:migrate-local / d1:migrate-remote)
-- so existing rows have mail_id_hex and rescue_id backfilled before indexing.

ALTER TABLE rescues ADD COLUMN mail_id_hex TEXT;
ALTER TABLE rescues ADD COLUMN rescuer_id_hex TEXT;
ALTER TABLE rescues ADD COLUMN revives_left INTEGER NOT NULL DEFAULT 3;
