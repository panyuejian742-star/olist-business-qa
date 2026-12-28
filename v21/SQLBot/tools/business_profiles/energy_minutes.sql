-- UCI 235. Run in psql from the extracted data directory in a new, isolated
-- database as the loader. No application role is created or granted access.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL DateStyle TO 'ISO, DMY';
CREATE SCHEMA energy;
CREATE TEMP TABLE meter_stage (
    d date, t time, active text, reactive text, v text, amps text,
    sub1 text, sub2 text, sub3 text
) ON COMMIT DROP;
\copy meter_stage FROM 'household_power_consumption.txt' WITH (FORMAT csv, HEADER true, DELIMITER ';')
CREATE TABLE energy.meter_minutes (
    sample_day date NOT NULL,
    sample_time time NOT NULL,
    sample_month text NOT NULL,
    hour_no integer NOT NULL,
    is_valid text NOT NULL,
    active_kw numeric,
    volts numeric,
    kitchen_wh numeric,
    laundry_wh numeric,
    climate_wh numeric,
    sum_wh numeric,
    present integer NOT NULL,
    slots integer NOT NULL,
    PRIMARY KEY (sample_day, sample_time),
    CHECK (present IN (0, 1) AND slots = 1 AND is_valid = present::text),
    CHECK (num_nonnulls(active_kw, volts, kitchen_wh, laundry_wh, climate_wh, sum_wh) = present * 6)
);
WITH clean AS (
    SELECT d, t, NULLIF(active, '?')::numeric AS kw, NULLIF(v, '?')::numeric AS volts,
           NULLIF(sub1, '?')::numeric AS a, NULLIF(sub2, '?')::numeric AS b,
           NULLIF(sub3, '?')::numeric AS c
    FROM meter_stage
)
INSERT INTO energy.meter_minutes
SELECT d, t, to_char(d, 'YYYY-MM'), EXTRACT(HOUR FROM t)::integer,
       (kw IS NOT NULL)::integer::text, kw, volts, a, b, c, a + b + c, (kw IS NOT NULL)::integer, 1
FROM clean;
ANALYZE energy.meter_minutes;
SELECT count(*) AS minutes, sum(present) AS observed,
       min(sample_day), max(sample_day), sum(sum_wh) AS submeter_wh
FROM energy.meter_minutes;
COMMIT;
