"""Business-independent cases for scope composition and explicit state restoration."""
import json
from pathlib import Path

import pytest
from apps.db import metric_query as api
from apps.db import fact_metrics as facts

ROOT = Path(__file__).resolve().parents[1]/'backend/business_profiles'


def catalog(name='service'):
    return json.loads((ROOT/f'{name}-v1.json').read_text('utf8'))['metric_catalog']


def resolve(q,history=(),name='service'):
    return api.resolve_scope(q,list(history),catalog(name))


def compile_statement(q):
    c=catalog()
    state=api.resolve_scope(q,[],c)
    payload=json.dumps(dict(metrics=state['metrics'],dimensions=state['dimensions']))
    return api.compile_plan(api.parse_plan(payload,c,state),state,c)['sql']


@pytest.mark.parametrize('text,start,end', [
    ('从2022年度到2023年度','2022-01','2024-01'),
    ('2023年到2023年','2023-01','2024-01'),
    ('2022至2024年','2022-01','2025-01'),
    ('2022年—2024年','2022-01','2025-01'),
    ('2023年 ~ 2024年','2023-01','2025-01'),
    ('2022年到2024年','2022-01','2025-01'),
    ('2023年12月到2024年2月','2023-12','2024-03'),
])
def test_multi_year_uses_real_calendar_endpoints(text,start,end):
    sc=resolve(text+'按产线统计产量。',name='factory')
    assert sc['period']==[start,end] and sc['dimensions']==['line']


@pytest.mark.parametrize('text',[
    '2024年到2023年','2022年到2025年','2021至2023年','2023年或2024年',
    '2023年到2024年3月','2022年到2023年第四季度','2022年到2023年和2024年',
    '2023年2月到2024年','截至2023年至2024年','2022年到2023年以后',
    '2022年至2023年到2024年','2023年到2024年上半年',
])
def test_do_not_infer_a_period_from_unclear_or_partial_years(text):
    with pytest.raises(api.MetricPlanError):
        resolve(text+'的合格率。',name='factory')


@pytest.mark.parametrize('noun,unit', [('托运单','张'),('检修记录','条'),('样件','件'),('报账单','笔')])
def test_noun_count_variants_share_the_same_catalog(noun,unit):
    c=catalog()
    c['entity']=dict(count='tickets',names=[noun])
    c['metrics']['tickets'].update(label=noun+'数',aliases=[])
    for text in [f'{noun}一共有几{unit}',f'总共有多少{unit}{noun}',f'{noun}合计多少{unit}',f'{noun}总共有多少']:
        sc=api.resolve_scope('2024年2月布朗克斯里已分派的'+text+'？',[],c)
        assert sc['metrics']==['tickets']
        assert sc['filters']=={'borough':['eq','BRONX'],'state_code':['eq','Assigned']}
    for bad in [f'{noun}有多少钱',f'异常{noun}有几{unit}',f'里程有多少{noun}']:
        with pytest.raises(api.MetricPlanError):
            api.resolve_scope('2024年1月布鲁克林'+bad,[],c)


@pytest.mark.parametrize('group',['按月份拆开来看','按月份拆开看','按月份分开统计','按月份分别列出'])
def test_break_down_only_a_named_dimension(group):
    sc=resolve('整个数据期'+group+'工单总量和办结率。')
    assert sc['metrics']==['tickets','rate'] and sc['dimensions']==['month']


@pytest.mark.parametrize('q,condition',[
    ('排除电话和网站',['not_in',['PHONE','ONLINE']]),
    ('不含手机端、电话',['not_in',['MOBILE','PHONE']]),
    ('除电话、移动端以外',['not_in',['PHONE','MOBILE']]),
    ('只看网站和手机端',['in',['ONLINE','MOBILE']]),
    ('仅统计电话、手机端以及网站',['in',['PHONE','MOBILE','ONLINE']]),
    ('只看网站或电话',['in',['ONLINE','PHONE']]),
    ('网站和电话之外的手机端',['eq','MOBILE']),
    ('只看电话和手机端以外的网站',['eq','ONLINE']),
    ('排除网站和电话后只看手机端',['eq','MOBILE']),
    ('排除网站和电话，只统计其余渠道',['not_in',['ONLINE','PHONE']]),
])
def test_combined_values_are_one_typed_predicate(q,condition):
    s=resolve('2024年1月布鲁克林，'+q+'的工单量。')
    assert s['filters']=={'channel':condition,'borough':['eq','BROOKLYN']}
    assert s['dimensions']==[]


def test_excluding_known_values_does_not_convert_to_an_explicit_subset():
    import sqlite3
    db=sqlite3.connect(':memory:')
    db.execute("attach database ':memory:' as civic")
    db.execute("create table civic.requests (ticket_id int,created_day text,channel_name text)")
    db.executemany("insert into civic.requests values (?, '2024-01-01', ?)",enumerate(['PHONE','MOBILE','ONLINE','UNKNOWN','NEW',None]))
    for q,n in [('排除电话和网站',3),('只看电话和网站',2),('电话和网站之外的手机端',1)]:
        sql=compile_statement('2024年1月'+q+'工单量。')
        assert db.execute(sql).fetchone()==(n,)


@pytest.mark.parametrize('text',[
    '只看电话或皇后区','排除电话和皇后区','网站和电话之外的电话',
    '网站和电话之外的火星渠道','电话或网站之外的手机端','排除网站但手机端除外',
    '只看电话和网站再排除电话','电话和网站','按未知对象拆开看','排除电话和短信',
    '只看电话和曼哈顿或网站','不要排除电话和网站','电话和网站之外的已关闭',
    '排除电话和网站或手机端','同时限定电话且网站',
])
def test_negation_mixed_axes_and_unresolved_conditions_block(text):
    with pytest.raises(api.MetricPlanError):
        resolve('2024年一季度'+text+'的工单量。')


@pytest.mark.parametrize('condition',[
    ['in',[]],['in',['PHONE']],['not_in',['PHONE','PHONE']],['in',['PHONE','not_a_value']],
    ['in','PHONE'],['not_in',['PHONE',None]],['in',['PHONE',['ONLINE']]],['ne',['PHONE','ONLINE']],
])
def test_compiler_revalidates_enumerated_sets(condition):
    with pytest.raises(api.MetricPlanError):
        facts._predicate(catalog()['dimensions']['channel'],condition)


def test_explicit_recovery_preserves_last_parse_but_never_jumps_a_reset():
    history=['2024年2月皇后区只看电话和网站的工单量。','改成银河区，其他不变。']
    with pytest.raises(api.MetricPlanError):
        resolve('只看已关闭，其他不变，工单量。',history)
    recovered=resolve('恢复上次有效条件，改查办结率。',history)
    assert recovered['filters']=={'borough':['eq','QUEENS'],'channel':['in',['PHONE','ONLINE']]}
    assert recovered['metrics']==['rate'] and recovered['period']==['2024-02','2024-03']
    with pytest.raises(api.MetricPlanError):
        resolve('恢复上次有效条件，工单量。',history+['新问题，查询未知字段。'])
    with pytest.raises(api.MetricPlanError):
        resolve('恢复上次有效条件，工单量。',history+['无效请求。']*32)


def test_undo_change_replays_filters_but_restores_projection_and_period():
    h=['2024年2月布朗克斯里的电话工单量。','换到下个月，网站的办结量。']
    original=resolve(h[0])
    assert resolve('撤销上轮修改。',h)==original
    assert resolve('取消行政区限制，其余照旧。',h+['撤销上轮修改。'])['filters']=={'channel':['eq','PHONE']}
    assert resolve('回到上个有效查询，改看办结率。',h+['未知渠道XYZ。'])['filters']['channel']==['eq','ONLINE']
    with pytest.raises(api.MetricPlanError):
        resolve('恢复上次有效条件。')


def test_state_and_noun_changes_work_across_different_catalogs():
    h=['2022年到2024年，杂货店里面高风险的检查单有几张？']
    sc=resolve('把杂货店换成医院，别的条件不变，按年份拆开看失败数。',h,'inspections')
    assert sc['period']==['2022-01','2025-01'] and sc['dimensions']==['year']
    assert sc['filters']=={'risk_level':['eq','Risk 1 (High)'],'facility':['eq','Hospital']}
    sc=resolve('2013年8月排除JFK和EWR，按航司查航班总量。',name='flights')
    assert sc['filters']=={'origin':['not_in',['JFK','EWR']]}


@pytest.mark.parametrize('metrics,dimensions', [
    (['finished'], ['borough']),
    (['tickets', 'rate'], ['borough']),
    (['tickets'], ['channel']),
    (['tickets'], []),
])
def test_repair_distinguishes_replacing_a_field_from_appending_to_it(metrics, dimensions):
    c = catalog()
    scope = resolve('2024年1月只看已关闭的工单量，按行政区统计。')
    proposal = dict(metrics=metrics, dimensions=dimensions)
    with pytest.raises(api.MetricPlanError) as error:
        facts.plan(proposal, c, scope)
    expected = dict(metrics=['tickets'], dimensions=['borough'])
    # Retry is a correction request to the model. No plan is accepted until
    # the returned projection has passed the same validation again.
    field = 'metrics' if metrics != expected['metrics'] else 'dimensions'
    assert f'{field} 必须恰好有 1 项' in str(error.value)
    if not set(proposal[field]).intersection(expected[field]):
        assert f'替换 {field} 数组为 {expected[field]}' in str(error.value)
    else:
        assert 'rate' in str(error.value) and 'tickets' not in str(error.value)
    assert 'Closed' not in str(error.value)
    assert facts.plan(expected, c, scope)['metrics'] == ['tickets']
    with pytest.raises(api.MetricPlanError):
        facts.plan(proposal, c, scope)
