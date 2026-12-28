-- BTS Border Crossing Entry Data, data.transportation.gov dataset keg4-3bc2.
-- Run with psql -X in the directory containing the full UTF-8 export as BTS.csv.
-- Keep only person counts, never add vehicle counts or infer absent rows.
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA gateways;
CREATE TEMP TABLE bts_export (
    port_name text, state_name text, port_code text, boundary text, month_label text,
    measure text, raw_value text, latitude text, longitude text, geo text
) ON COMMIT DROP;
\copy bts_export FROM 'BTS.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
CREATE TABLE gateways.passenger_months (
    month_start date NOT NULL, year_key text COLLATE "C" NOT NULL,
    month_key text COLLATE "C" NOT NULL, state_name text COLLATE "C" NOT NULL,
    boundary text COLLATE "C" NOT NULL CHECK (boundary IN ('US-Canada Border','US-Mexico Border')),
    port_ref text COLLATE "C" NOT NULL, transport text COLLATE "C" NOT NULL,
    people bigint CHECK(people>=0), absent int NOT NULL CHECK(absent=(people IS NULL)::int),
    PRIMARY KEY(month_start, port_ref, transport)
);
INSERT INTO gateways.passenger_months
SELECT first_day, to_char(first_day,'YYYY'), to_char(first_day,'YYYY-MM'), state_name,
       boundary, port_code||' '||port_name, measure, amount, (amount IS NULL)::int
FROM (
    SELECT *, to_date('01 '||month_label,'DD Mon YYYY') AS first_day,
           nullif(replace(raw_value,',',''),'')::bigint AS amount
    FROM bts_export
    WHERE right(month_label,4) IN ('2021','2022','2023','2024')
      AND measure IN ('Personal Vehicle Passengers','Bus Passengers','Train Passengers','Pedestrians')
) x;
ANALYZE gateways.passenger_months;
COMMIT;
