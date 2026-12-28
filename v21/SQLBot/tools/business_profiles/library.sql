-- City of Chicago, Libraries - Circulation by Location, 2023 and 2024.
-- Use psql -X in the directory containing both exports, on a new database.
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA lending;
CREATE TEMP TABLE src (
    branch text NOT NULL, address text, city text, zip text,
    jan text, feb text, mar text, apr text, may text, jun text,
    jul text, aug text, sep text, oct text, nov text, dec text,
    ytd text, location text, edition integer DEFAULT 2023
) ON COMMIT DROP;
\copy src(branch,address,city,zip,jan,feb,mar,apr,may,jun,jul,aug,sep,oct,nov,dec,ytd,location) FROM 'Chicago2023.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
ALTER TABLE src ALTER COLUMN edition SET DEFAULT 2024;
\copy src(branch,address,city,zip,jan,feb,mar,apr,may,jun,jul,aug,sep,oct,nov,dec,ytd,location) FROM 'Chicago2024.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
CREATE TABLE lending.branch_months (
    month_start date NOT NULL, year_code text COLLATE "C" NOT NULL,
    month_code text COLLATE "C" NOT NULL, branch_name text COLLATE "C" NOT NULL,
    zip_code text COLLATE "C" NOT NULL CHECK (zip_code SIMILAR TO '[0-9]{5}'),
    activity text COLLATE "C" NOT NULL,
    circulation integer NOT NULL CHECK (circulation >= 0),
    zero_flag integer NOT NULL CHECK (zero_flag=(circulation=0)::int),
    PRIMARY KEY (month_start, branch_name)
);
-- Exclude separate system-wide series such as renewals and downloads.
-- The annual total is for reconciliation only. A zero is an observation.
INSERT INTO lending.branch_months
SELECT d, edition::text, to_char(d,'YYYY-MM'), branch, zip,
       CASE WHEN qty=0 THEN 'ZERO' ELSE 'POSITIVE' END, qty, (qty=0)::int
FROM src
CROSS JOIN LATERAL unnest(ARRAY[jan,feb,mar,apr,may,jun,jul,aug,sep,oct,nov,dec])
    WITH ORDINALITY AS m(amount, n)
CROSS JOIN LATERAL (
    SELECT make_date(edition,n::int,1) AS d,
           CASE WHEN amount ~ '^([0-9]+|[0-9]{1,3}(,[0-9]{3})+)$'
                THEN replace(amount,',','')::integer END AS qty
) AS facts
WHERE nullif(zip,'') IS NOT NULL AND nullif(address,'') IS NOT NULL;
DO $$
BEGIN
    IF (SELECT count(*) FROM lending.branch_months) <> 1944 OR EXISTS (
        SELECT 1 FROM src s
        LEFT JOIN (
            SELECT branch_name, year_code, sum(circulation) AS annual
            FROM lending.branch_months GROUP BY branch_name, year_code
        ) b ON b.branch_name=s.branch AND b.year_code=s.edition::text
        WHERE nullif(s.zip,'') IS NOT NULL
          AND b.annual IS DISTINCT FROM replace(s.ytd,',','')::bigint
    ) THEN
        RAISE EXCEPTION 'Unexpected branch count or disagreement with source YTD';
    END IF;
END $$;
ANALYZE lending.branch_months;
COMMIT;
