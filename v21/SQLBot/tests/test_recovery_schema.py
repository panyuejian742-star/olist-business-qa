"""The import schema must also work with the application's default SQL dialect."""
from pathlib import Path

import pytest

from apps.db.sql_grounding import SQLGroundingError, catalog_from_schema, validate_sql_grounding


@pytest.mark.parametrize('dialect', [None, 'postgres'])
def test_monthly_streams_loader_exposes_only_declared_fields(dialect):
    loader = Path(__file__).resolve().parents[1] / 'tools/business_profiles/recovery.sql'
    start = 'CREATE TABLE sanitation.monthly_streams ('
    ddl = start + loader.read_text('utf8').split(start)[1].split(');')[0] + ')'
    catalog = catalog_from_schema(ddl, dialect=dialect)
    assert set(catalog.tables[('sanitation', 'monthly_streams')]) == {
        'month_start', 'year_code', 'month_code', 'borough_name',
        'zone_code', 'material_code', 'tons', 'blank_flag',
    }
    validate_sql_grounding('SELECT SUM(tons) FROM sanitation.monthly_streams', catalog, dialect)
    with pytest.raises(SQLGroundingError):
        validate_sql_grounding('SELECT SUM(weight) FROM sanitation.monthly_streams', catalog, dialect)
