-- UCI 597, Productivity Prediction of Garment Employees, DOI 10.24432/C51S6D.
-- Run with psql -X in the directory of the original CSV, in an empty database.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL DateStyle TO 'ISO, MDY';
CREATE SCHEMA garment;
CREATE TEMP TABLE raw_output (
    work_day date NOT NULL CHECK (work_day >= DATE '2015-01-01' AND work_day < DATE '2015-03-12'),
    part_of_month text, department text NOT NULL CHECK (btrim(department) IN ('sweing','finishing')),
    weekday text NOT NULL, team_no integer NOT NULL CHECK (team_no BETWEEN 1 AND 12),
    target numeric NOT NULL, smv numeric, wip integer, overtime integer NOT NULL,
    incentive numeric, idle_time numeric, idle_men integer, style_changes integer NOT NULL,
    worker_units numeric, actual numeric NOT NULL
) ON COMMIT DROP;
\copy raw_output FROM 'garments_worker_productivity.csv' WITH (FORMAT csv, HEADER true)
CREATE TABLE garment.team_days (
    work_day date NOT NULL, month_key text COLLATE "C" NOT NULL,
    department text COLLATE "C" NOT NULL, weekday text COLLATE "C" NOT NULL,
    team_no integer NOT NULL, target numeric NOT NULL, actual numeric NOT NULL,
    wip integer, overtime integer NOT NULL, style_changes integer NOT NULL,
    hit_flag integer NOT NULL, unit_weight integer NOT NULL,
    PRIMARY KEY (work_day, department, team_no)
);
INSERT INTO garment.team_days
SELECT work_day, to_char(work_day,'YYYY-MM'),
       CASE WHEN btrim(department)='sweing' THEN 'sewing' ELSE btrim(department) END,
       weekday, team_no, target, actual, wip, overtime, style_changes, (actual>=target)::integer, 1
FROM raw_output;
ANALYZE garment.team_days;
COMMIT;
