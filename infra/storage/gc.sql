BEGIN;
DO $$
BEGIN
    IF EXISTS (
        SELECT FROM pg_roles WHERE rolname = 'pipeline_gc'
        AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'Refusing to reuse a privileged role for GC';
    END IF;
END $$;
SELECT 'CREATE ROLE pipeline_gc LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pipeline_gc') \gexec
\password pipeline_gc
ALTER ROLE pipeline_gc SET default_transaction_read_only = on;
GRANT USAGE ON SCHEMA public TO pipeline_gc;
GRANT SELECT (id, status) ON submissions TO pipeline_gc;
GRANT SELECT (id, submission_id, state) ON media_operations TO pipeline_gc;

CREATE OR REPLACE VIEW gc_protected_keys AS
    SELECT quarantine_key AS key FROM media_assets
    UNION ALL
    SELECT event #>> '{payload,source,key}' FROM media_outbox;
GRANT SELECT ON gc_protected_keys TO pipeline_gc;
COMMIT;
