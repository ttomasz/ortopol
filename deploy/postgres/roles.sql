-- Roles, database and extensions for ortopol, as on the server (2026-11-28).
-- Run once on a fresh cluster, as the superuser:
--   sudo -u postgres psql -X -v ON_ERROR_STOP=1 -f roles.sql
-- then give the monitor role its password (kept in the gitignored cloud/monitor.env):
--   sudo -u postgres psql -X -c '\password ortopol_monitor'
-- Needs shared_preload_libraries = 'pg_stat_statements' (50-ortopol.conf) and a
-- restart first, or CREATE EXTENSION pg_stat_statements succeeds but the view errors.

-- The app: OS user ortopol over the Unix socket (peer auth). Workers on other
-- machines (cloud/remote_worker.sh) use the same role over an SSH tunnel with a
-- SCRAM password: sudo -u postgres psql -X -c '\password ortopol'
-- It owns its database, so `ortopol migrate` creates the tables. Its transactions
-- are a few statements with no I/O in between, so 1 min idle inside one means a bug;
-- the server ends the session, which also releases its sheet lock (D39).
CREATE ROLE ortopol LOGIN;
ALTER ROLE ortopol SET idle_in_transaction_session_timeout = '1min';

CREATE DATABASE ortopol OWNER ortopol;
REVOKE ALL ON DATABASE ortopol FROM PUBLIC;  -- CONNECT and TEMP

-- Read-only monitoring (cloud/monitor_workers.sh, tools/queue_tui.py), over an SSH
-- tunnel to 127.0.0.1:5432 with a SCRAM password. Privileges refuse every write;
-- default_transaction_read_only is only a second guard, since a session can unset it.
CREATE ROLE ortopol_monitor LOGIN CONNECTION LIMIT 3;
ALTER ROLE ortopol_monitor SET default_transaction_read_only = on;
ALTER ROLE ortopol_monitor SET statement_timeout = '15s';
ALTER ROLE ortopol_monitor SET idle_in_transaction_session_timeout = '1min';
-- Query text of other roles in pg_stat_statements and pg_stat_activity.
GRANT pg_read_all_stats TO ortopol_monitor;
GRANT CONNECT ON DATABASE ortopol TO ortopol_monitor;

\connect ortopol

-- Created by the superuser, so 0001_init.sql's CREATE EXTENSION IF NOT EXISTS is a
-- no-op for the app role, which can't create them.
CREATE EXTENSION postgis;

GRANT USAGE ON SCHEMA public TO ortopol_monitor;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO ortopol_monitor;
-- Tables that migrations create later, as ortopol.
ALTER DEFAULT PRIVILEGES FOR ROLE ortopol IN SCHEMA public
    GRANT SELECT ON TABLES TO ortopol_monitor;

-- After the grants, as on the server: its views are already granted to PUBLIC.
CREATE EXTENSION pg_stat_statements;
