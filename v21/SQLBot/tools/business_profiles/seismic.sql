-- USGS FDSN event catalog. Use psql -X in the directory with earthquakes.csv on a new database.
-- Time interval and magnitude cutoff identify the frozen query, not a complete catalog.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL TIME ZONE 'UTC';
CREATE SCHEMA seismic;
CREATE TEMP TABLE raw_events (
    origin timestamptz NOT NULL CHECK (origin >= '2018-01-01' AND origin < '2023-01-01'),
    latitude numeric NOT NULL CHECK (latitude BETWEEN -90 AND 90),
    longitude numeric NOT NULL CHECK (longitude BETWEEN -180 AND 180),
    depth numeric NOT NULL, magnitude numeric NOT NULL CHECK (magnitude >= 5.5),
    mag_type text, nst text, gap text, dmin text, rms text, net text, event_id text PRIMARY KEY,
    updated text, place text, kind text NOT NULL CHECK (kind='earthquake'),
    horizontal_error text, depth_error text, mag_error text, mag_nst text,
    status text, source_location text, source_mag text
) ON COMMIT DROP;
\copy raw_events FROM 'earthquakes.csv' WITH (FORMAT csv, HEADER true)
CREATE TABLE seismic.events (
    event_id text PRIMARY KEY, event_day date NOT NULL,
    month_key text COLLATE "C" NOT NULL, year_key text COLLATE "C" NOT NULL,
    hour_key integer NOT NULL CHECK (hour_key BETWEEN 0 AND 23),
    depth_class text COLLATE "C" NOT NULL, latitude_group text COLLATE "C" NOT NULL,
    depth_km numeric NOT NULL, magnitude numeric NOT NULL
);
INSERT INTO seismic.events
SELECT event_id,origin::date,to_char(origin,'YYYY-MM'),to_char(origin,'YYYY'),
       extract(hour from origin)::integer,
       CASE WHEN depth < 70 THEN 'Shallow' WHEN depth < 300 THEN 'Intermediate' ELSE 'Deep' END,
       CASE WHEN latitude < 0 THEN 'South' WHEN latitude > 0 THEN 'North' ELSE 'Equator' END,
       depth,magnitude FROM raw_events;
CREATE INDEX events_day ON seismic.events(event_day);
ANALYZE seismic.events;
COMMIT;
