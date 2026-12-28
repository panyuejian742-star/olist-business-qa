"""Constrained selector gets type information but no SQL or executable plan."""
import json
import pytest
from test_metric_portability import factory

@pytest.mark.parametrize('question,history,metrics,axes', [
    ('2023年10月甲线的单班最高产量和良品率。',[],['单班最高产量','合格率'],[]),
    ('按月份统计2024年上半年的日均产量，按日均产量降序取前三名。',[],['日均产量'],['月份']),
    ('下一月呢？',['2023年12月按生产线统计良品数和合格率。'],['合格件数','合格率'],['生产线']),
    ('改到上个月，依然只统计2班的良品率。',['2023年8月甲线的总产量。'],['合格率'],[]),
])
def test_roles_are_explicit_but_require_a_model_selection(question,history,metrics,axes):
    api,cat=factory()
    scope=api.resolve_scope(question,history,cat)
    msg=api.planner_task(question,history,cat,scope)
    assert msg['output_terms']==metrics
    assert msg['grouping_terms']==axes
    assert all(isinstance(label,str) for label in msg['available_metrics'].values())
    assert 'shift_facts' not in str(msg) and 'good_units' not in str(msg)
    with pytest.raises(api.MetricPlanError):
        api.parse_plan('{"metrics":["output_qty"],"dimensions":[]}',cat,scope)


def test_continuation_never_turns_alternatives_into_conjunction():
    api,cat=factory()
    hist=['2023年3月甲线产量。']
    for word in ('依然','仍然','还是','仍旧','照旧'):
        sc=api.resolve_scope('换到同年2月，'+word+'只看合格率。',hist,cat)
        assert sc['filters']=={'line':['eq','A']} and sc['period']==['2023-02','2023-03']
    with pytest.raises(api.MetricPlanError):
        api.resolve_scope('2024年产量还是合格率？',hist,cat)


def test_absent_dimension_array_is_only_safe_with_no_grouping():
    api,cat=factory()
    sc=api.resolve_scope('2023年甲线的总产量。',[],cat)
    p=api.parse_plan(json.dumps({'metrics':['output_qty']}),cat,sc)
    assert p['metrics']==['output_qty'] and p['dimensions']==[]
    with pytest.raises(api.MetricPlanError):
        api.parse_plan('{"metrics":["output_qty"]}',cat,api.resolve_scope('2023年按产线分组统计总产量',[],cat))
    with pytest.raises(api.MetricPlanError):
        api.parse_plan('{"metrics":["output_qty"],"dimensions":null}',cat,sc)
