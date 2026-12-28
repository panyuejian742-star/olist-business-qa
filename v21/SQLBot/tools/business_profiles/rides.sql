-- March 2019 trips in the seaborn-data taxis.csv snapshot, by local pickup.
-- Use psql -X in the file directory. Run once on an empty database.
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA dispatch;
CREATE TEMP TABLE raw_rides (
    pickup timestamp, dropoff timestamp, passengers int, distance numeric,
    fare numeric, tip numeric, tolls numeric, total numeric, color text,
    payment text, pickup_zone text, dropoff_zone text,
    pickup_borough text, dropoff_borough text
) ON COMMIT DROP;
\copy raw_rides FROM 'taxis.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
CREATE TABLE dispatch.rides (
    ride_date date NOT NULL, day_code text COLLATE "C" NOT NULL,
    car_color text COLLATE "C" NOT NULL, payment_code text COLLATE "C" NOT NULL,
    origin text COLLATE "C" NOT NULL,
    meter numeric NOT NULL, tip numeric NOT NULL, billed numeric NOT NULL,
    distance numeric NOT NULL, passengers integer NOT NULL
);
INSERT INTO dispatch.rides
SELECT pickup::date, to_char(pickup,'YYYY-MM-DD'), color,
       coalesce(payment,'unknown'), coalesce(pickup_borough,'unknown'),
       fare, tip, total, distance, passengers
FROM raw_rides
WHERE pickup >= timestamp '2019-03-01' AND pickup < timestamp '2019-04-01';
ANALYZE dispatch.rides;
COMMIT;
