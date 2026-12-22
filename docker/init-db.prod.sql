-- Runs once, when the production database volume is first created.
--
-- Extensions only. init-db.sql is the development version: it also creates a
-- reporting login with a known password and logs every statement, neither of
-- which belongs in production. The migrations create everything else.
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";
CREATE EXTENSION IF NOT EXISTS "btree_gin";
CREATE EXTENSION IF NOT EXISTS "vector";
