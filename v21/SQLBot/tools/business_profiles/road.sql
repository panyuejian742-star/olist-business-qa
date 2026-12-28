-- UCI 492, Metro Interstate Traffic Volume, John Hogue. CC BY 4.0.
-- Run psql -X in the directory of the decompressed traffic.csv, on an empty database.
-- Local station timestamps. Multiple weather reports do not constitute extra vehicle passes.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL DateStyle TO 'ISO, YMD';
CREATE SCHEMA highway;
CREATE TEMP TABLE raw_traffic (
    holiday text, temp numeric, rain_1h numeric, snow_1h numeric, clouds_all integer,
    weather_main text NOT NULL, weather_description text,
    date_time timestamp NOT NULL CHECK (date_time = date_trunc('hour', date_time)),
    traffic_volume integer NOT NULL CHECK (traffic_volume >= 0)
) ON COMMIT DROP;
\copy raw_traffic FROM 'traffic.csv' WITH (FORMAT csv, HEADER true)
CREATE TABLE highway.hourly_counts (
    stamp timestamp PRIMARY KEY, traffic_day date NOT NULL,
    month_key text COLLATE "C" NOT NULL, year_key text COLLATE "C" NOT NULL,
    hour_key integer NOT NULL CHECK (hour_key BETWEEN 0 AND 23),
    weather text COLLATE "C" NOT NULL, weekday text COLLATE "C" NOT NULL,
    day_type text COLLATE "C" NOT NULL, volume integer NOT NULL CHECK (volume >= 0)
);
DO $$
BEGIN
    IF EXISTS (SELECT date_time FROM raw_traffic GROUP BY date_time
               HAVING min(traffic_volume) <> max(traffic_volume)) THEN
        RAISE EXCEPTION 'Conflicting hourly volumes in source. Review the affected timestamps.';
    END IF;
END $$;
INSERT INTO highway.hourly_counts
SELECT date_time, date_time::date, to_char(date_time,'YYYY-MM'), to_char(date_time,'YYYY'),
       extract(hour from date_time)::integer,
       CASE WHEN count(DISTINCT weather_main) = 1 THEN min(weather_main) ELSE 'Mixed' END,
       to_char(date_time,'FMDay'),
       CASE WHEN extract(isodow from date_time) > 5 THEN 'Weekend' ELSE 'Weekday' END,
       min(traffic_volume)
FROM raw_traffic GROUP BY date_time;
CREATE INDEX hourly_counts_day ON highway.hourly_counts(traffic_day);
ANALYZE highway.hourly_counts;
COMMIT;
