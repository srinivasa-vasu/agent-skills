/*
 * Export per-node usage counters and activity as JSON (usage/<node>.json).
 * Works on YugabyteDB (YSQL) and PostgreSQL.
 *
 * Index/table counters, pg_stat_statements, pg_stat_database and pg_stat_activity are kept PER
 * NODE in YSQL: run this against EVERY tserver (same database), otherwise "unused index" findings
 * are unsafe. On PostgreSQL run it against the primary (and each read replica, if they serve reads).
 *
 *   ysqlsh -h <node> -d <db> -X -q -f export-usage.sql -o usage/<node>.json
 *   psql   -h <host> -d <db> -X -q -f export-usage.sql -o usage/<host>.json
 *   ... -v stmt_limit=5000 ...    keep the top 5000 statements by calls AND the top 5000 by total time
 *                                 (default 0: every statement in pg_stat_statements)
 *
 * Statement text is normalized by pg_stat_statements (constants become $n). The activity snapshot
 * is aggregated (no query text). Read-only.
 */
\set ON_ERROR_STOP on
\if :{?stmt_limit}
\else
  \set stmt_limit 0
\endif
\pset format unaligned
\pset tuples_only on
\pset pager off
SET default_transaction_read_only = on;
SET statement_timeout = '300s';

SELECT to_regproc('yb_servers') IS NOT NULL AS is_yb \gset

-- pg_stat_statements wherever the extension is installed (not only on the search_path)
SELECT COALESCE(
         (SELECT format('%I.pg_stat_statements', n.nspname) FROM pg_extension e
          JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'pg_stat_statements'),
         CASE WHEN to_regclass('pg_stat_statements') IS NOT NULL THEN 'pg_stat_statements' END,
         '') AS pss \gset
SELECT :'pss' <> '' AND has_table_privilege(:'pss', 'SELECT') AS has_pss \gset
-- when pg_stat_statements was last reset (pg_stat_statements_info, PG14+ / YSQL on PG15): the start
-- of the window its counters cover; otherwise they cover the time since the server started
SELECT CASE WHEN :'pss' <> '' THEN COALESCE(to_regclass(regexp_replace(:'pss', 'pg_stat_statements$',
            'pg_stat_statements_info'))::text, '') ELSE '' END AS pssi \gset
\if :has_pss
SELECT :'pssi' <> '' AND has_table_privilege(:'pssi', 'SELECT') AS has_pssi \gset
\else
\set has_pssi false
\endif
\if :has_pssi
SELECT stats_reset AS stmts_reset FROM :pssi \gset
\else
\set stmts_reset ''
\endif

\if :has_pss
-- every statement by default; with stmt_limit=N, the top N by calls plus the top N by total time
-- (a statement that runs rarely but costs the most is kept too). Total time is total_exec_time on
-- PG13+ / YSQL on PG15, total_time before.
SELECT COALESCE(jsonb_agg(to_jsonb(s) - 'rc' - 'rt'), '[]') AS stmts FROM (
  SELECT * FROM (
    SELECT p.*,
           row_number() OVER (ORDER BY p.calls DESC) AS rc,
           row_number() OVER (ORDER BY COALESCE((to_jsonb(p) ->> 'total_exec_time')::float8,
                                                (to_jsonb(p) ->> 'total_time')::float8) DESC) AS rt
    FROM :pss p
    WHERE p.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
  ) x
  WHERE :stmt_limit = 0 OR x.rc <= :stmt_limit OR x.rt <= :stmt_limit
) s \gset
\else
\set stmts null
\endif

SELECT jsonb_build_object(
  'format', 'yb-schema-review/usage/v1',
  'meta', jsonb_build_object(
    'exported_at', now(),
    'engine',      CASE WHEN :'is_yb' THEN 'yugabytedb' ELSE 'postgresql' END,
    'database',    current_database(),
    'dbid',        (SELECT oid FROM pg_database WHERE datname = current_database()),
    'node',        COALESCE(host(inet_server_addr()), 'local'),
    'in_recovery', pg_is_in_recovery(),
    'stats_reset', (SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()),
    -- the counters (table/index usage, statements) cover the time since their reset, else since start
    'postmaster_start',  pg_postmaster_start_time(),
    'statements_reset',  NULLIF(:'stmts_reset', '')::timestamptz,
    'statements_source', NULLIF(:'pss', ''),
    'statements_limit',  :stmt_limit
  ),
  -- compact counters the analyzer reads
  'index_usage', (SELECT COALESCE(jsonb_agg(jsonb_build_object(
      'schema', schemaname, 'table', relname, 'index', indexrelname,
      'idx_scan', idx_scan, 'idx_tup_read', idx_tup_read)), '[]')
    FROM pg_stat_user_indexes),
  'table_usage', (SELECT COALESCE(jsonb_agg(jsonb_build_object(
      'schema', schemaname, 'table', relname,
      'seq_scan', seq_scan, 'seq_tup_read', seq_tup_read, 'idx_scan', idx_scan,
      'n_tup_ins', n_tup_ins, 'n_tup_upd', n_tup_upd, 'n_tup_del', n_tup_del)), '[]')
    FROM pg_stat_user_tables),
  -- the full views, for the reviewer (every column the server version has)
  'pg_stat_database',       (SELECT to_jsonb(d) FROM pg_stat_database d WHERE d.datname = current_database()),
  'pg_stat_user_tables',    (SELECT COALESCE(jsonb_agg(to_jsonb(t)), '[]') FROM pg_stat_user_tables t),
  'pg_stat_user_indexes',   (SELECT COALESCE(jsonb_agg(to_jsonb(i)), '[]') FROM pg_stat_user_indexes i),
  'pg_statio_user_tables',  (SELECT COALESCE(jsonb_agg(to_jsonb(t)), '[]') FROM pg_statio_user_tables t),
  -- connections at collection time, aggregated (run it at peak for a representative picture)
  'activity', (SELECT COALESCE(jsonb_agg(a), '[]') FROM (
      SELECT datname, usename, application_name, state, count(*) AS sessions,
             max(now() - xact_start)::text AS longest_xact
      FROM pg_stat_activity
      WHERE backend_type IS NULL OR backend_type = 'client backend'
      GROUP BY 1, 2, 3, 4) a),
  'statements', :'stmts'::jsonb
)::text;
