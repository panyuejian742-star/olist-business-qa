"""Conversation, schema isolation and non-commerce aggregation contracts."""
import json
from pathlib import Path

import pytest
import sqlglot

from test_metric_query import CAT, m


@pytest.mark.parametrize('year,month,offset', [(2016,12,1),(2018,1,-1),(2020,2,1),(2017,11,-1)])
@pytest.mark.parametrize('form',['compact','short','ordinary','spaced'])
def test_adjacent_month_is_bound_to_the_last_confirmed_month(year,month,offset,form):
    shift = ('上一月','前一月','上个月','上 一 个 月') if offset<0 else ('下一月','次月','下个月','下 一 个 月')
    word=shift[['compact','short','ordinary','spaced'].index(form)]
    history=['2016年6月RJ州的订单数。',f'新问题，{year}年{month}月SP州实际送达的订单，支付客单价是多少？']
    scope=m.resolve_scope(f'改到{word}，支付客单价四舍五入到两位小数。',history,CAT)
    first=year*12+month-1+offset
    assert scope['period']==[f'{i//12}-{i%12+1:02}' for i in (first,first+1)]
    assert scope['state']=='SP' and scope['date_basis']=='delivery' and scope['precision']==2


@pytest.mark.parametrize('question', ['上一月或下一月的订单数','下下月订单数','次月初的订单数',
                                      '下一月的前五天订单数','今年下一月订单数','本月订单数',
                                      '上两月的订单数','下一个季度的订单数','下月和次月订单数'])
def test_inexact_period_is_not_a_full_month(question):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(question,['2017年10月订单数'],CAT)


@pytest.mark.parametrize('history',[[],['2017年订单数。'],['2017年6月1日订单数。'],
                                    ['2017年5月订单数。','新问题，2018年上半年订单数。']])
def test_no_anchor_no_relative_guess(history):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('改到下一月，订单数。',history,CAT)


def test_adjacent_bare_followup_moves_filters_once():
    h=['2017年12月SP州已送达订单中，整单支付总额超过60 BRL的订单数。','下一月呢？']
    sc=m.resolve_scope('次月呢？',h,CAT)
    assert sc['period']==['2018-02','2018-03'] and sc['state']=='SP'
    assert any(p['field']=='order_payment_total' and p['value']=='60' for p in sc['filters'])
    assert sc['metric_hint']=='orders'


def factory():
    from apps.db import metric_query as api
    profile=Path(__file__).resolve().parents[1]/'backend/business_profiles/factory-v1.json'
    return api,json.loads(profile.read_text('utf8'))['metric_catalog']


def compile_factory(q, h=(), raw=None):
    api,cat=factory()
    sc=api.resolve_scope(q,list(h),cat)
    if raw is None:
        raw={k:sc[k] for k in ('metrics','dimensions')}
    plan=api.parse_plan(json.dumps(raw),cat,sc)
    return api.compile_plan(plan,sc,cat)


def test_calendar_scopes_reusable_by_different_catalogs():
    result=compile_factory('换到下一月，合格率保留两位小数。',['2023年12月甲线的总产量。'])
    assert "2024-01-01" in result['sql'] and "2024-02-01" in result['sql']
    assert "line_code = 'A'" in result['sql'] and "GROUP BY" not in result['sql']
    assert 'NULLIF' in result['sql'] and 'ROUND' in result['sql']
    assert result['tables']==['shift_facts']


def test_weighting_and_real_data_gaps():
    import sqlite3
    cx=sqlite3.connect(':memory:')
    cx.executescript("""
        attach database ':memory:' as production;
        create table production.shift_facts(work_date text,work_month text,line_code text,shift_no integer,units integer,good_units integer);
        insert into production.shift_facts values
        ('2023-02-01','2023-02','A',1,20,15),('2023-02-01','2023-02','A',2,80,75),
        ('2023-02-03','2023-02','A',2,100,100),('2023-02-28','2023-02','B',1,0,0),
        ('2023-03-01','2023-03','B',2,100,1);
    """)
    q='2023年2月按生产线分组，依次列出生产线、总产量、合格率、日均产量。按产量降序。'
    result=compile_factory(q)
    sql=sqlglot.transpile(result['sql'],read='postgres',write='sqlite')[0]
    assert cx.execute(sql).fetchall()==[('A',200,95,100),('B',0,None,0)]
    cx.close()


def test_typed_filters_and_explicit_clear():
    hist=['2023年11月一线班次为2的合格件数。']
    a=compile_factory('次月呢？',hist)
    assert "shift_no = 2" in a['sql'] and "line_code = 'A'" in a['sql']
    b=compile_factory('取消生产线限制，其他条件不变，查询合格率。',hist)
    assert 'line_code' not in b['sql'] and "shift_no = 2" in b['sql']
    c=compile_factory('新问题，2024年1月总产量。',hist)
    assert 'line_code' not in c['sql'] and 'shift_no' not in c['sql']


@pytest.mark.parametrize('question',['2024年1月一线和二线的产量。','2034年产量。','2023年班次为9的合格率。',
    '2023年按工人分组统计总产量。','2023年总产量和利润。','2023年总产量同比增长率。','每天生产成本。',
    '2023年总产量超过200的班组数。','2023年按未知班组排名前五的产量。','2023年上一月的产量。'])
def test_non_fact_and_unsupported_do_not_silently_query(question):
    api,cat=factory()
    with pytest.raises(api.MetricPlanError):
        compile_factory(question)


def test_untrusted_plan_cannot_add_table_filter_or_aggregate():
    api,cat=factory()
    q='2023年一线的产量。'
    scope=api.resolve_scope(q,[],cat)
    for p in [{'metrics':['missing'],'dimensions':[]},{'metrics':['good_qty'],'dimensions':[],'sql':'untrusted'},
              {'metrics':['output_qty'],'dimensions':['unlisted']},{'metrics':['output_qty'],'dimensions':[], 'top':True}]:
        with pytest.raises(api.MetricPlanError):
            api.parse_plan(json.dumps(p),cat,scope)
    msg=json.dumps(api.planner_task(q,[],cat,scope),ensure_ascii=False)
    assert 'shift_facts' not in msg and 'order_status' not in msg and 'units' not in msg
    assert 'output_qty' in msg


def test_profiles_are_bound_by_workspace_and_datasource(monkeypatch):
    api,cat=factory()
    monkeypatch.setenv('SQLBOT_METRIC_BINDINGS',json.dumps({'9:7':cat['id'],'9:2':'../bad'}))
    assert api.bound_profile(9,7)==cat
    assert api.bound_profile(8,7) is None
    with pytest.raises(api.MetricPlanError):
        api.bound_profile(9,2)


@pytest.mark.parametrize('q',[
    '2023年11月三线总产量','2024年不含甲班的良品数','2024年2月按部门统计产量',
    '2023年四季度产量与电费','2024年1月凌晨总产量','2024年产量和能耗',
    '2023年生产线为其他的合格率','2023年的2班之后的合格率','2023年1月或2月的产量',
    '2023年1月按产线的产量降序、合格率升序','2023年产量按产线排名',
    '2024年只要有产量的产线','2024年1月的2班或3班总产量'])
def test_qualifiers_never_widen_to_entire_fact_table(q):
    api,cat=factory()
    with pytest.raises(api.MetricPlanError):
        api.resolve_scope(q,[],cat)


def test_units_cannot_be_days_and_metric_cannot_be_a_rank():
    sql=compile_factory('2023年12月1班到2班，按班次统计单班最高产量。')['sql']
    assert 'shift_no BETWEEN 1 AND 2' in sql and "MAX(units)" in sql
    assert "2023-12-01" in sql and '2024-01-01' in sql


def test_order_by_unrounded_aggregate_then_stable_key():
    sql=compile_factory('2024年按月统计合格率，按合格率降序取前3名，保留两位小数。')['sql']
    order=sql.partition('ORDER BY')[2]
    assert 'ROUND' not in order and 'SUM(' in order and 'DESC NULLS LAST' in order
    assert 'work_month ASC' in order and 'LIMIT 3' in order


def test_last_complete_n_months_and_reset():
    api,cat=factory()
    scope=api.resolve_scope('截至2024年1月最近3个月，按月统计合格率。',[],cat)
    assert scope['period']==['2023-11','2024-02'] and scope['dimensions']==['month']
    with pytest.raises(api.MetricPlanError):
        api.resolve_scope('该月产量',['2023年全年的产量'],cat)


def test_no_silent_substitution_of_model_metrics():
    api,cat=factory()
    for raw in [{'metrics':['good_qty'],'dimensions':[]},{'metrics':['output_qty'],'dimensions':['line']}]:
        with pytest.raises(api.MetricPlanError):
            compile_factory('2023年甲线产量。',raw=raw)
    result=compile_factory('2023年甲线总产量和合格率。',raw={'metrics':['pass_rate','output_qty'],'dimensions':[]})
    assert [f['id'] for f in result['result_columns']]==['output_qty','pass_rate']
    assert api.metric_table({'fields':['output_qty']},cat)['columns'][0]['name']=='产量'


def test_validate_again_at_compile_and_block_cross_binding():
    api,cat=factory()
    q='2023年甲线产量'
    sc=api.resolve_scope(q,[],cat)
    plan=api.parse_plan('{"metrics":["output_qty"],"dimensions":[]}',cat,sc)
    for change in [dict(catalog='other'),dict(period=['2001-01','2023-03']),
                   dict(filters={'line':['eq','C']}),dict(filters={'shift':['eq',True]})]:
        with pytest.raises(api.MetricPlanError):
            api.compile_plan(plan,{**sc,**change},cat)
    with pytest.raises(api.MetricPlanError):
        api.compile_plan(plan,sc,{**cat,'table':'wrong.name'})


def test_config_never_falls_back_on_invalid_mapping(monkeypatch):
    api,cat=factory()
    for val in ['42','{"9:7":"unknown-v1"}','{"9:7":"factory-v1","9:7":"factory-v1"}']:
        monkeypatch.setenv('SQLBOT_METRIC_BINDINGS',val)
        with pytest.raises(api.MetricPlanError):
            api.bound_profile(9,7)
