"""Schema-derived row nouns, bound events, ranking and context boundaries."""
import json
from pathlib import Path

import pytest
from apps.db import metric_query as api
from apps.db import fact_metrics as facts

DIR = Path(__file__).resolve().parents[1] / 'backend/business_profiles'


def cat(name):
    return json.loads((DIR / (name + '-v1.json')).read_text('utf8'))['metric_catalog']


def resolve(q, history=(), name='service'):
    return api.resolve_scope(q, list(history), cat(name))


@pytest.mark.parametrize('noun,verb', [('包裹','揽收'), ('工件','入库'), ('报修单','登记')])
def test_entity_phrasing_does_not_depend_on_an_industry(noun, verb):
    profile = cat('service')
    profile['entity'] = dict(names=[noun], count='tickets', actions=[verb], via='channel')
    profile['metrics']['tickets'].update(label=noun+'数', aliases=[])
    facts.validate(profile)
    for q in [f'2024年1月每天有多少{noun}？', f'2024年1月每天有几件{noun}？']:
        sc = api.resolve_scope(q, [], profile)
        assert sc['metrics']==['tickets'] and sc['dimensions']==['day']
    sc = api.resolve_scope(f'2024年2月通过网站{verb}的{noun}，按行政区看办结率。', [], profile)
    assert sc['metrics']==['rate'] and sc['dimensions']==['borough']
    assert sc['filters']=={'channel':['eq','ONLINE']}
    with pytest.raises(api.MetricPlanError):
        api.resolve_scope(f'2024年2月通过网站退回的{noun}，按行政区看办结率。', [], profile)


@pytest.mark.parametrize('bad', [
    {'count':'rate'}, {'actions':['']}, {'names':['办结率']}, {'names':['电话']},
    {'via':'hour'}, {'via':'unknown'}, {'count':'unknown'}, {'names':[]},
    {'actions':['已关闭']}, {'sql':'SELECT 1'}, {'names':['']},
])
def test_invalid_contract_cannot_hide_a_metric_or_value(bad):
    c = cat('service')
    c['entity'] = dict(names=['包裹'], count='tickets', actions=['揽收'], via='channel')
    c['entity'].update(bad)
    with pytest.raises(api.MetricPlanError):
        facts.validate(c)


@pytest.mark.parametrize('degree,top,desc', [
    ('最高的前','3',True),('最多的','两',True),('最少的前','一',False),
    ('最低的','2',False),('最高的前','十',True),
])
def test_ranked_dimensions_derive_direction_and_limit(degree, top, desc):
    q = f'2023年5月，产量{degree}{top}个生产线。'
    scope = resolve(q, name='factory')
    assert scope['dimensions']==['line'] and scope['order']==['output_qty',desc]
    assert scope['top']=={'十':10,'两':2,'一':1}.get(top, int(top) if top.isdigit() else 0)
    c = cat('factory')
    raw = dict(metrics=['output_qty'], dimensions=['line'])
    sql = api.compile_plan(api.parse_plan(json.dumps(raw),c,scope),scope,c)['sql']
    assert (' DESC' in sql)==desc and sql.endswith('LIMIT '+str(scope['top']))


def test_rank_not_confused_with_measure_or_relative_window():
    sc=resolve('2013年2月，平均航距最短的前两家航空公司。',name='flights')
    assert sc['order']==['dist_avg',False] and sc['dimensions']==['carrier'] and sc['top']==2
    sc=resolve('2024年全年按产线统计单班最高产量。',name='factory')
    assert sc['metrics']==['peak_qty'] and not sc['order']


@pytest.mark.parametrize('phrase', ['整个数据期','全部数据期间','整个统计周期','所有可用数据'])
def test_full_scope_uses_declared_coverage(phrase):
    sc=resolve(phrase+'的平均电压。',name='energy')
    assert sc['period']==cat('energy')['coverage']


def test_typed_scope_survives_edits_and_exclusion():
    prior=['2024年2月布鲁克林网站工单的平均办结时长。','换成曼哈顿，别的条件不变。']
    scope=resolve('改为2024年3月，其他不变，统计受理量。',prior)
    assert scope['filters']=={'borough':['eq','MANHATTAN'],'channel':['eq','ONLINE']}
    assert scope['metrics']==['tickets'] and scope['period']==['2024-03','2024-04']
    sc=resolve('去掉行政区限制，保留其余条件，按小时查办结率。',prior)
    assert sc['filters']=={'channel':['eq','ONLINE']} and sc['dimensions']==['hour']
    sc=resolve('2024年2月不含手机端，统计其余受理渠道的办结量。')
    assert sc['filters']=={'channel':['ne','MOBILE']} and not sc['dimensions']


@pytest.mark.parametrize('q', [
    '2024年2月按未知单位看工单量。','2024年2月通过电话退回的工单量。',
    '2024年2月通过曼哈顿提交的工单量。','2024年2月通过邮件提交的工单量。',
    '2024年2月提交的故障工单量。','2024年2月其他渠道的工单量。',
    '2024年2月排除电话，统计其他行政区的工单量。','2024年2月网站，统计其他渠道的工单量。',
    '2024年1月整个数据期工单量。','2024年1月工单量最高的前0个行政区。',
    '2024年1月工单量最高的前3个未知机构。','2024年1月工单量最低的前3个行政区降序。',
    '2024年1月工单量最高的前3个行政区和前2个渠道。','2024年1月工单量最低的行政区。',
    '2024年1月每个行政区各取工单量最高的前3个渠道。','2024年1月上报失败的工单量。',
    '2024年1月，有多少紧急工单？','2024年1月的办结工单数和未知工单数。',
])
def test_unknown_qualifiers_and_inconsistent_limits_still_block(q):
    with pytest.raises(api.MetricPlanError):
        resolve(q)


def test_unresolved_turn_is_a_boundary_not_a_reason_to_restore_stale_state():
    prev=['2024年1月电话工单量。','改成神秘渠道，其他不变。']
    with pytest.raises(api.MetricPlanError):
        resolve('只看已关闭，其余照旧，统计办结量。',prev)
    with pytest.raises(api.MetricPlanError):
        resolve('新问题，按渠道统计工单量。',prev[:1])
    assert not resolve('2024年2月按渠道统计工单量。',prev[:1])['filters']


@pytest.mark.parametrize('phrase', ['排在前二的','排名前2名的','最高的前两家','前2名的'])
def test_metric_first_rank_phrasing(phrase):
    s=resolve('2013年3月航班总量'+phrase+'航空公司。',name='flights')
    assert s['top']==2 and s['order']==['flights',True] and s['dimensions']==['carrier']


def test_named_edit_must_match_prior_filter_and_same_axis():
    prior=['2024年2月网站已分派工单量。']
    changed=resolve('把网站换成电话，其他条件不变。',prior)
    assert changed['filters']=={'channel':['eq','PHONE'],'state_code':['eq','Assigned']}
    assert changed['metrics']==['tickets']
    for edit in ['把网站换成皇后区','把电话换成网站','网站或者电话','网站和电话','把网站换成电话和移动端']:
        with pytest.raises(api.MetricPlanError):
            resolve(edit+'，其他条件不变，工单量。',prior)


def test_no_fresh_start_with_unresolved_prior_and_explicit_continuation():
    with pytest.raises(api.MetricPlanError):
        resolve('换到2024年3月，保留其他条件，查工单量。',['2024年1月来自新区域的工单量。'])
    with pytest.raises(api.MetricPlanError):
        resolve('2024年3月其他条件照旧，查工单量。')


@pytest.mark.parametrize('q', [
    '2024年1月工单量最多的前二十个行政区，取前5名。',
    '2024年1月工单量排名最后的两个行政区。',
    '2024年1月工单量排在前两名的保密单位。',
    '2024年1月工单量最低的前2个行政区，再按渠道各取前2名。',
    '2024年1月工单量前三个月份。',
    '2024年1月工单量排在前三名的行政区之外。',
])
def test_unbounded_or_ambiguous_rank_stays_unresolved(q):
    with pytest.raises(api.MetricPlanError):
        resolve(q)
