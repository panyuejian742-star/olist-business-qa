-- nycflights13, Rdatasets CSV with rownames, local psql, empty database.
-- This domain defines late as an observed arrival at least 15 minutes late.
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA aviation;
CREATE TEMP TABLE flight_stage (
    row_id integer, y integer, m integer, d integer, dep_time integer,
    planned integer, departure_delta integer, arr_time integer, expected integer,
    arrival_delta integer, carrier text, flight integer, tailnum text, origin text,
    dest text, air_minutes integer, distance_mi integer, dep_hour integer,
    dep_minute integer, time_hour text
) ON COMMIT DROP;
\copy flight_stage FROM 'flights.csv' WITH (FORMAT csv, HEADER true)
CREATE TABLE aviation.departures (
    row_id integer NOT NULL, flight_day date NOT NULL, flight_month text NOT NULL,
    dep_hour integer NOT NULL, carrier text NOT NULL, origin text NOT NULL,
    dest text NOT NULL, departure_delta integer, arrival_delta integer,
    air_minutes integer, distance_mi integer, late integer NOT NULL,
    observed integer NOT NULL,
    PRIMARY KEY (row_id),
    CHECK (dep_hour BETWEEN 0 AND 23 AND late BETWEEN 0 AND observed AND observed IN (0,1))
);
INSERT INTO aviation.departures
SELECT row_id, make_date(y,m,d), to_char(make_date(y,m,d),'YYYY-MM'), dep_hour,
       carrier, origin, dest, departure_delta, arrival_delta, air_minutes, distance_mi,
       CASE WHEN arrival_delta >= 15 THEN 1 ELSE 0 END,
       (arrival_delta IS NOT NULL)::integer
FROM flight_stage;
CREATE INDEX departure_day ON aviation.departures(flight_day);
ANALYZE aviation.departures;
SELECT count(*), sum(observed), sum(late), count(DISTINCT flight_day)
FROM aviation.departures;
COMMIT;
