-- NYC Open Data, DSNY Monthly Tonnage Data (ebb7-mvp5), monthly district series.
-- Run psql -X on an empty isolated database from the DSNY.csv directory.
-- Preserve the source tons, including blanks. Keep the two-digit local code.
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA sanitation;
-- Parse numbers only after the period filter. Early years include thousands separators.
CREATE TEMP TABLE raw_sanitation (
    period_text text, borough_name text, district_code text, refuse text,
    paper text, mgp text, residential text, school text, leaves text,
    trees text, other_material text, borough_id text
) ON COMMIT DROP;
\copy raw_sanitation FROM 'DSNY.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
CREATE TABLE sanitation.monthly_streams (
    month_start date NOT NULL, year_code text COLLATE "C" NOT NULL,
    month_code text COLLATE "C" NOT NULL, borough_name text COLLATE "C" NOT NULL,
    zone_code text COLLATE "C" NOT NULL CHECK (zone_code SIMILAR TO '[1-5]-[0-9]{2}'),
    material_code text COLLATE "C" NOT NULL,
    tons numeric, blank_flag integer NOT NULL CHECK (blank_flag=(tons IS NULL)::int),
    PRIMARY KEY(month_start, zone_code, material_code)
);
INSERT INTO sanitation.monthly_streams
SELECT to_date(period_text,'YYYY / MM'),left(period_text,4),replace(period_text,' / ','-'),
       borough_name,borough_id||'-'||district_code,stream.code,
       CASE WHEN stream.amount ~ '^[0-9]{1,3}(,[0-9]{3})+([.][0-9]+)?$'
            THEN replace(stream.amount,',','')::numeric ELSE stream.amount::numeric END,
       (stream.amount IS NULL)::int
FROM raw_sanitation
CROSS JOIN LATERAL (VALUES
    ('REF',refuse),('PAPER',paper),('MGP',mgp),('HOME',residential),
    ('SCHOOL',school),('LEAVES',leaves),('TREE',trees),('OTHER',other_material)
) AS stream(code,amount)
WHERE left(period_text,4) IN ('2021','2022','2023','2024');
ANALYZE sanitation.monthly_streams;
COMMIT;
