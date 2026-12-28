-- UCI 501, Beijing Multi-Site Air Quality, CC BY 4.0. Use psql -X in an
-- empty database, in the directory with observations.csv (see portable-metrics.md).
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA monitoring;
CREATE TEMP TABLE raw_observations (
    reading_day date NOT NULL CHECK (reading_day >= DATE '2013-03-01' AND reading_day < DATE '2017-03-01'),
    reading_hour integer NOT NULL CHECK (reading_hour BETWEEN 0 AND 23),
    site_name text NOT NULL, direction text, pm25 numeric, pm10 numeric, temp_c numeric
) ON COMMIT DROP;
\copy raw_observations FROM 'observations.csv' WITH (FORMAT csv, HEADER true, NULL 'NA')
CREATE TABLE monitoring.hourly_observations (
    reading_day date NOT NULL, reading_hour integer NOT NULL, site_name text COLLATE "C" NOT NULL,
    sample_year text COLLATE "C" NOT NULL, sample_month text COLLATE "C" NOT NULL,
    direction text COLLATE "C" NOT NULL, pm25 numeric, pm10 numeric, temp_c numeric,
    available integer NOT NULL, unit_weight integer NOT NULL,
    PRIMARY KEY (reading_day, reading_hour, site_name)
);
INSERT INTO monitoring.hourly_observations
SELECT reading_day, reading_hour, site_name, to_char(reading_day,'YYYY'), to_char(reading_day,'YYYY-MM'),
       coalesce(direction,'[missing]'), pm25, pm10, temp_c, (pm25 IS NOT NULL)::integer, 1
FROM raw_observations;
ANALYZE monitoring.hourly_observations;
COMMIT;
