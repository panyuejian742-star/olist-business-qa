-- Steel Industry Energy Consumption, UCI 851, DOI 10.24432/C52G8C, CC BY 4.0.
-- From the extracted CSV directory, use psql -X and a fresh isolated database.
-- Read the recorded timestamps literally. In particular, do not shift midnight.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL DateStyle TO 'ISO, DMY';
CREATE SCHEMA mill;
CREATE TEMP TABLE raw_power (
    stamp timestamp PRIMARY KEY CHECK (stamp>=DATE '2018-01-01' AND stamp<DATE '2019-01-01'),
    usage_kwh numeric NOT NULL, lag_kvarh numeric NOT NULL, lead_kvarh numeric NOT NULL,
    co2 numeric, lag_pf numeric NOT NULL, lead_pf numeric NOT NULL, seconds_in_day integer NOT NULL,
    day_type text NOT NULL, weekday text NOT NULL, load_type text NOT NULL,
    CHECK (seconds_in_day=extract(epoch from stamp::time) AND seconds_in_day%900=0),
    CHECK (weekday=to_char(stamp,'FMDay')),
    CHECK (day_type=CASE WHEN extract(isodow from stamp)>5 THEN 'Weekend' ELSE 'Weekday' END)
) ON COMMIT DROP;
\copy raw_power FROM 'Steel_industry_data.csv' WITH (FORMAT csv, HEADER true)
CREATE TABLE mill.power_samples (
    stamp timestamp PRIMARY KEY, sample_day date NOT NULL, month_key text COLLATE "C" NOT NULL,
    hour_key integer NOT NULL CHECK (hour_key BETWEEN 0 AND 23),
    load_type text COLLATE "C" NOT NULL CHECK (load_type IN ('Light_Load','Medium_Load','Maximum_Load')),
    day_type text COLLATE "C" NOT NULL, weekday text COLLATE "C" NOT NULL,
    usage_kwh numeric NOT NULL, lag_kvarh numeric NOT NULL, lead_kvarh numeric NOT NULL,
    lag_pf numeric NOT NULL, lead_pf numeric NOT NULL
);
INSERT INTO mill.power_samples
SELECT stamp,stamp::date,to_char(stamp,'YYYY-MM'),extract(hour from stamp)::integer,
       load_type,day_type,weekday,usage_kwh,lag_kvarh,lead_kvarh,lag_pf,lead_pf
FROM raw_power;
CREATE INDEX power_day ON mill.power_samples(sample_day);
ANALYZE mill.power_samples;
COMMIT;
