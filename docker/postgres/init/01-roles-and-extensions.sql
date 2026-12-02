-- Runs once, on first initialisation of the data volume (docker-entrypoint-initdb.d).
-- Extensions are ALSO created by Alembic revision 0001 (IF NOT EXISTS), so a managed database (RDS) that
-- does not run this script still ends up with them, provided the migrator role may create extensions.
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS postgis;

-- Two roles (SPEC 2.4: per-role statement_timeout / lock_timeout):
--   food      = owner / migrator (POSTGRES_USER). Long statements allowed, short lock waits so a migration
--               queued behind a long transaction fails fast instead of blocking all traffic behind it.
--   food_app  = the API/workers. DML only, tight timeouts.
ALTER ROLE food SET statement_timeout = 0;
ALTER ROLE food SET lock_timeout = '5s';

CREATE ROLE food_app LOGIN PASSWORD 'food_app';
ALTER ROLE food_app SET statement_timeout = '5s';
ALTER ROLE food_app SET lock_timeout = '2s';
ALTER ROLE food_app SET idle_in_transaction_session_timeout = '30s';
GRANT CONNECT ON DATABASE food TO food_app;
GRANT USAGE ON SCHEMA public TO food_app;
-- Tables created later by the migrator are automatically usable by the app role.
ALTER DEFAULT PRIVILEGES FOR ROLE food IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO food_app;
ALTER DEFAULT PRIVILEGES FOR ROLE food IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO food_app;
-- Lets the app read pg_stat_statements for /admin/debug/slow-queries (SUPER_ADMIN, dev only).
GRANT pg_read_all_stats TO food_app;
