-- TTL cleanup for aisuite_schema embeddings tables (pg_cron, master credentials).
-- Daily at 07:00 UTC, drops embeddings_* tables whose newest created_at is
-- older than 30 days. Excluded tables and tables without a US state code in
-- the name (e.g. embeddings_cms_regs) are never dropped.
-- Run step by step (not as one script): Step A in "vectordb",
-- Steps B-D in "postgres". Both as the master user.
-- =====================================================================


-- STEP A. Cleanup function (in "vectordb")
--   Args: schema, retention_days, keep_latest_per_state, dry_run,
--         time_column, exclude_tables
--   State is read from the start (embeddings_ne_...) or end (..._ne) of the
--   table name; tables without a US state code are skipped, never dropped.
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION aisuite_schema.ttl_drop_old_embedding_tables(
    target_schema         text,
    retention_days        integer DEFAULT 30,
    keep_latest_per_state boolean DEFAULT true,
    dry_run               boolean DEFAULT true,
    time_column           text    DEFAULT 'created_at',
    exclude_tables        text[]  DEFAULT ARRAY[]::text[]
)
RETURNS TABLE (v_table text, v_state text, v_newest_row timestamptz, v_action text)
LANGUAGE plpgsql
AS $$
DECLARE
    r          record;
    newest     timestamptz;
    latest_tbl text;
    state_codes CONSTANT text[] := ARRAY[
        'al','ak','az','ar','ca','co','ct','de','fl','ga','hi','id','il','in','ia',
        'ks','ky','la','me','md','ma','mi','mn','ms','mo','mt','ne','nv','nh','nj',
        'nm','ny','nc','nd','oh','ok','or','pa','ri','sc','sd','tn','tx','ut','vt',
        'va','wa','wv','wi','wy','dc','pr','vi','gu','as','mp'];
BEGIN
    CREATE TEMP TABLE IF NOT EXISTS _ttl_tables (
        table_name text, state text, newest_row timestamptz, has_time_col boolean
    ) ON COMMIT DROP;
    TRUNCATE _ttl_tables;

    -- 1) Find the embeddings tables in the schema, their state and age
    FOR r IN
        SELECT c.relname AS table_name,
               CASE
                   WHEN split_part(substr(c.relname, 12), '_', 1) = ANY (state_codes)
                       THEN split_part(substr(c.relname, 12), '_', 1)
                   WHEN substring(c.relname from '_([a-z]{2})$') = ANY (state_codes)
                       THEN substring(c.relname from '_([a-z]{2})$')
               END AS state,
               EXISTS (
                   SELECT 1 FROM pg_attribute a
                   WHERE a.attrelid = c.oid AND a.attname = time_column
                     AND NOT a.attisdropped
               ) AS has_time_col
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = target_schema
          AND c.relkind = 'r'
          AND c.relname LIKE 'embeddings\_%'
          AND NOT (c.relname = ANY (exclude_tables))
    LOOP
        newest := NULL;
        IF r.has_time_col THEN
            EXECUTE format('SELECT max(%I) FROM %I.%I', time_column, target_schema, r.table_name)
                INTO newest;
        END IF;
        INSERT INTO _ttl_tables VALUES (r.table_name, r.state, newest, r.has_time_col);
    END LOOP;

    -- 2) Decide and act
    FOR r IN SELECT * FROM _ttl_tables ORDER BY state NULLS FIRST, newest_row NULLS FIRST LOOP
        v_table := r.table_name;
        v_state := r.state;
        v_newest_row := r.newest_row;

        SELECT t.table_name INTO latest_tbl
        FROM _ttl_tables t
        WHERE t.state = r.state AND t.newest_row IS NOT NULL
        ORDER BY t.newest_row DESC
        LIMIT 1;

        IF r.state IS NULL THEN
            v_action := 'SKIP (state not recognised)';
        ELSIF NOT r.has_time_col THEN
            v_action := format('SKIP (no column %s)', time_column);
        ELSIF r.newest_row IS NULL THEN
            v_action := 'SKIP (empty table, check by hand)';
        ELSIF keep_latest_per_state AND r.table_name = latest_tbl THEN
            v_action := 'KEEP (newest for state)';
        ELSIF r.newest_row >= now() - make_interval(days => retention_days) THEN
            v_action := 'KEEP (within retention)';
        ELSIF dry_run THEN
            v_action := 'WOULD DROP';
        ELSE
            BEGIN
                SET LOCAL lock_timeout = '5s';
                EXECUTE format('DROP TABLE IF EXISTS %I.%I', target_schema, r.table_name);
                v_action := 'DROPPED';
            EXCEPTION WHEN lock_not_available THEN
                v_action := 'SKIP (table in use)';
            END;
        END IF;

        RETURN NEXT;
    END LOOP;
END;
$$;

-- Dry run (changes nothing):
SELECT v_state, v_table, v_newest_row, v_action
FROM aisuite_schema.ttl_drop_old_embedding_tables('aisuite_schema', 30, false, true, 'created_at',
     ARRAY['emb_42_cfr_part_438', 'emb_mce_checklist_state_user_guide', 'embeddings_cms_regs'])
ORDER BY v_state, v_newest_row DESC;


-- Make the function owned by the shared owner role (same as the tables),
-- so it doesn't depend on one personal/rotating login.
-- Run as the master user, connected to vectordb.
ALTER FUNCTION aisuite_schema.ttl_drop_old_embedding_tables(text, integer, boolean, boolean, text, text[])
    OWNER TO aisuite_app_owner;

-- ---------------------------------------------------------------------
-- STEP B. Enable pg_cron (one time, in "postgres")
--   1) CDK (database-construct.ts) sets shared_preload_libraries to
--      pg_stat_statements,pg_tle,pg_cron. After deploy, reboot the instance.
--   2) In the "postgres" database, as the master (rds_superuser) user:
-- ---------------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS pg_cron;


-- ---------------------------------------------------------------------
-- STEP C. Safe test first (in "postgres")
--   Dry run every 5 minutes: proves pg_cron works and has permission,
--   WITHOUT dropping anything. Check after ~5 minutes, then remove it.
-- ---------------------------------------------------------------------
SELECT cron.schedule_in_database(
    'ttl-test-dryrun',
    '*/5 * * * *',
    $$SELECT * FROM aisuite_schema.ttl_drop_old_embedding_tables('aisuite_schema', 30, false, true, 'created_at', ARRAY['emb_42_cfr_part_438', 'emb_mce_checklist_state_user_guide', 'embeddings_cms_regs'])$$,
    'vectordb'
);

-- After ~5 minutes: expect status = succeeded
SELECT status, return_message, start_time
FROM cron.job_run_details ORDER BY start_time DESC LIMIT 3;

-- Then remove the test job
SELECT cron.unschedule('ttl-test-dryrun');


-- ---------------------------------------------------------------------
-- STEP D. Schedule (in "postgres"; 07:00 UTC = 2 AM US Eastern)
--   One job per schema. For another schema, copy this with a new job name.
-- ---------------------------------------------------------------------
SELECT cron.schedule_in_database(
    'ttl-aisuite_schema',
    '0 7 * * *',
    $$SELECT * FROM aisuite_schema.ttl_drop_old_embedding_tables('aisuite_schema', 30, false, false, 'created_at', ARRAY['emb_42_cfr_part_438', 'emb_mce_checklist_state_user_guide', 'embeddings_cms_regs'])$$,
    'vectordb'
);

SELECT cron.schedule(
    'purge-cron-history',
    '0 0 * * *',
    $$DELETE FROM cron.job_run_details WHERE end_time < now() - interval '7 days'$$
);
