-- Runs once when the Postgres volume is first created: an empty database for `make test`
-- so the lifecycle fixture never touches the live `rotto` database.
CREATE DATABASE rotto_test;
