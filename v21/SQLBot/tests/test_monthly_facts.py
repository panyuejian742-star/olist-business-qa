"""Monthly sources cannot answer partial-day questions using month start as a proxy."""
import json
from pathlib import Path

import pytest

from apps.db import metric_query as api, fact_metrics as facts


def monthly():
    p = Path(__file__).resolve().parents[1] / 'backend/business_profiles/factory-v1.json'
    cat = json.loads(p.read_bytes())['metric_catalog']
    return {**cat, 'date_grain':'month', 'coverage':['2023-01-01','2025-01-01']}


@pytest.mark.parametrize('q',['2024年2月1日的产量','2024年2月10日到2024年2月14日的产量','2024-05-07的产量'])
def test_partial_month_is_never_reinterpreted_as_monthly_data(q):
    with pytest.raises(api.MetricPlanError):
        api.resolve_scope(q, [], monthly())


def test_compiler_blocks_unaligned_month_even_if_scope_is_replaced():
    cat = monthly()
    scope = api.resolve_scope('2024年2月的产量', [], cat)
    assert scope['period'] == ['2024-02','2024-03']
    plan = facts.plan({'dimensions':[], 'metrics':['output_qty']}, cat, scope)
    assert facts.compile_query(plan,scope,cat)['success']
    with pytest.raises(api.MetricPlanError):
        facts.compile_query(plan,{**scope,'period':['2024-02-01','2024-02-24']},cat)


@pytest.mark.parametrize('change',[{'date_grain':'minute'},{'coverage':['2023-01-02','2025-01-01']}])
def test_catalog_grain_and_coverage_must_agree(change):
    with pytest.raises(api.MetricPlanError):
        facts.validate({**monthly(),**change})
