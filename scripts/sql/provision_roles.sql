-- Runtime role provisioning (run once per database by a DBA; NOT part of Alembic because roles are cluster-wide).
-- psql -v app_role=bsc_app -v app_password='...' -v owner_role=bsc -v dbname=bsc -f provision_roles.sql
--
-- owner_role (migrations): owns the tables and runs Alembic.
-- app_role   (runtime):    DML only, NOT superuser, NOT owner, NO BYPASSRLS, so row-level security applies.

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS', :'app_role', :'app_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_role') \gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOBYPASSRLS', :'app_role', :'app_password') \gexec

SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'dbname', :'app_role') \gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'app_role') \gexec
-- Tables created later by the owner (Alembic) get DML grants automatically:
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', :'owner_role', :'app_role') \gexec
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO %I', :'owner_role', :'app_role') \gexec
-- Tables that already exist:
SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I', :'app_role') \gexec
SELECT format('REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.audit_logs FROM %I', :'app_role')
WHERE to_regclass('public.audit_logs') IS NOT NULL \gexec
