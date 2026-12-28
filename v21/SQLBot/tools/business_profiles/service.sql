-- 311 Service Requests (NYC Open Data, erm2-nwe9), DOT snapshot.
-- Run psql -X -f service.sql in the directory containing requests.csv,
-- only against an empty test database. Do not overwrite the current schema.
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA civic;
CREATE TEMP TABLE staging (
    ticket_id bigint PRIMARY KEY, opened timestamp NOT NULL, closed timestamp,
    agency text NOT NULL CHECK (agency = 'DOT'), borough text NOT NULL, status_code text NOT NULL,
    channel_name text NOT NULL, issue text NOT NULL,
    CHECK (opened >= timestamp '2023-12-01' AND opened < timestamp '2024-04-01')
) ON COMMIT DROP;
\copy staging FROM 'requests.csv' WITH (FORMAT csv, HEADER true)
CREATE TABLE civic.requests (
    ticket_id bigint PRIMARY KEY,
    created_day date NOT NULL,
    created_month text NOT NULL,
    created_hour integer NOT NULL CHECK (created_hour BETWEEN 0 AND 23),
    borough text NOT NULL, status_code text NOT NULL, channel_name text NOT NULL, issue text NOT NULL,
    finished_flag integer NOT NULL, unit_weight integer NOT NULL, elapsed_minutes numeric
);
INSERT INTO civic.requests
SELECT ticket_id, opened::date, to_char(opened,'YYYY-MM'), extract(hour FROM opened)::integer,
       borough, status_code, channel_name, issue, (status_code='Closed')::integer, 1,
       CASE WHEN status_code='Closed' AND closed >= opened
            THEN extract(epoch FROM (closed-opened)) / 60.0 END
FROM staging;
CREATE INDEX requests_by_day ON civic.requests(created_day);
ANALYZE civic.requests;
COMMIT;
