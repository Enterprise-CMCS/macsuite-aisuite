-- TTL cleanup: drop tables in aisuite_schema whose created_at is 30+ days old (weekly via pg_cron).

-- 1) Schema for cron job functions
CREATE SCHEMA IF NOT EXISTS cron_jobs;

-- 2) Simple cleanup function
CREATE OR REPLACE FUNCTION cron_jobs.drop_old_tables(
    retention_days integer DEFAULT 30,
    exclude_tables text[]  DEFAULT ARRAY['embeddings_cms_regs', 'emb_42_cfr_part_438', 'emb_mce_checklist_state_user_guide']
)	
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    tbl      record;
    ts_value timestamp;
BEGIN
    FOR tbl IN
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = 'aisuite_schema'
          AND NOT (tablename = ANY (exclude_tables))
    LOOP
        -- Peek 1 row's created_at (fast; assumes all rows in a table were created together)
        EXECUTE format('SELECT created_at FROM aisuite_schema.%I LIMIT 1', tbl.tablename)
            INTO ts_value;

        -- Drop if created 30+ days ago
        IF ts_value IS NOT NULL
           AND ts_value <= now() - make_interval(days => retention_days) THEN
            EXECUTE format('DROP TABLE IF EXISTS aisuite_schema.%I', tbl.tablename);
        END IF;
    END LOOP;
END;
$$;

-- 3) Weekly cron job (Sundays at 00:00 UTC) using the default 30-day retention and exclusions.
--    Re-running this file updates the same job.
SELECT cron.schedule(
    'drop-old-tables',
    '@weekly',
    'SELECT cron_jobs.drop_old_tables()'
);