-- Chicago Data Portal, Food Inspections 4ijn-s7e5. psql -X in the directory
-- containing inspections.csv, with the six columns in exactly this order.
-- Use a disposable empty database; this file creates a new schema.
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA oversight;
CREATE TEMP TABLE raw_inspections (
    inspection_id bigint PRIMARY KEY, inspected timestamp NOT NULL,
    facility_type text, risk text, inspection_type text NOT NULL, results text NOT NULL,
    CHECK (inspected >= timestamp '2022-01-01' AND inspected < timestamp '2025-01-01'),
    CHECK (results IN ('Pass','Pass w/ Conditions','Fail','Not Ready',
                      'Business Not Located','Out of Business','No Entry'))
) ON COMMIT DROP;
\copy raw_inspections FROM 'inspections.csv' WITH (FORMAT csv, HEADER true)
CREATE TABLE oversight.inspections (
    inspection_id bigint PRIMARY KEY, inspected_day date NOT NULL,
    inspected_month text COLLATE "C" NOT NULL, inspected_year text COLLATE "C" NOT NULL,
    venue text COLLATE "C" NOT NULL, risk_code text COLLATE "C" NOT NULL,
    reason text COLLATE "C" NOT NULL, disposition text COLLATE "C" NOT NULL,
    evaluated_flag integer NOT NULL, fail_flag integer NOT NULL,
    pass_flag integer NOT NULL, condition_flag integer NOT NULL, unit_weight integer NOT NULL
);
INSERT INTO oversight.inspections
SELECT inspection_id, inspected::date, to_char(inspected,'YYYY-MM'), to_char(inspected,'YYYY'),
       coalesce(nullif(facility_type,''),'[missing]'), coalesce(nullif(risk,''),'[missing]'),
       inspection_type, results, (results IN ('Pass','Pass w/ Conditions','Fail'))::integer,
       (results='Fail')::integer, (results='Pass')::integer, (results='Pass w/ Conditions')::integer, 1
FROM raw_inspections;
CREATE INDEX inspections_by_day ON oversight.inspections(inspected_day);
ANALYZE oversight.inspections;
COMMIT;
