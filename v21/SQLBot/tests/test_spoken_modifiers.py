"""Composition tests for user-specified data scope, qualified values and field edits."""
import json
from pathlib import Path

import pytest
from apps.db import metric_query as qa
from apps.db import fact_metrics as facts

ROOT = Path(__file__).resolve().parents[1]


def cat(domain):
    name = 'tools/business_profiles/olist.json' if domain == 'olist' else f'backend/business_profiles/{domain}-v1.json'
    return json.loads((ROOT/name).read_text('utf8'))['metric_catalog']


@pytest.mark.parametrize('domain', ['air','energy','factory','service','flights','garment','mobility','inspections'])
@pytest.mark.parametrize('expression', [
    '这套数据从头到尾', '按这份数据从头到尾', '库里这批数据从头至尾',
    '用这组数据能查到的全部时间', '本数据集可以查到的完整时段',
    '这份数据所覆盖的全部时间', '从这批数据的第一天到最后一天',
    '系统里这份数据可查的整个时间范围',
])
def test_container_and_temporal_quantifier_have_to_compose(domain, expression):
    c = cat(domain)
    metric = next(iter(c['metrics'].values()))['label']
    want = qa.resolve_scope('全部历史，'+metric+'。', [], c)
    assert qa.resolve_scope(expression+'，'+metric+'。', [], c) == want


@pytest.mark.parametrize('change', [
    '把日期筛选去掉','将时间范围的限制取消','时间条件移除','把对日期的筛选条件清掉',
    '日期范围的限制解除','将时间筛选条件清除','把日期的限制给去掉',
])
def test_inverted_period_change_keeps_non_temporal_slots(change):
    for name,start in [('service','2024年2月皇后区网站的工单量。'),
                       ('air','2015年3月万柳西南风的有效读数。'),
                       ('flights','2013年3月EWR的计划航班数。')]:
        c = cat(name)
        before = qa.resolve_scope(start, [], c)
        assert before['filters']
        assert qa.policy_refusal(change,c) is None
        assert qa.resolve_scope(change+'，其余条件不动。', [start], c) == {**before,'period':c['coverage']}
        assert qa.resolve_scope('撤销上轮修改。', [start,change], c) == before


@pytest.mark.parametrize('axis,value,command', [
    ('channel','ONLINE','把渠道的限制去掉'),('channel','ONLINE','将受理渠道筛选移除'),
    ('borough','QUEENS','把对行政区的筛选条件取消'),('borough','QUEENS','辖区条件清掉'),
])
def test_drop_just_the_named_predicate(axis,value,command):
    c = cat('service')
    h = ['2024年2月皇后区网站的工单量。']
    original = qa.resolve_scope(h[0], [], c)
    filters = original['filters'].copy()
    assert filters.pop(axis)==['eq',value]
    assert qa.resolve_scope(command+'，其他条件不变。',h,c)=={**original,'filters':filters}


@pytest.mark.parametrize('label,first,second', [
    ('园区','滨海','市北'),('产区','西部','东部'),('分公司','蓝海','东湖'),('客运站','汀兰','石桥')
])
def test_qualified_values_are_scoped_to_their_declared_axis(label,first,second):
    c = cat('service')
    # The short and long keys overlap the first character of the type.
    c['dimensions']['borough'].update(label=label, aliases=[], values={
        'QUEENS':[first,first+label[0]],'BRONX':[second,second+label[0]]})
    facts.validate(c)
    h = [f'2024年2月{first}{label}的电话工单量。']
    first_scope = qa.resolve_scope(h[0],[],c)
    assert first_scope['filters']=={'borough':['eq','QUEENS'],'channel':['eq','PHONE']}
    turn = f'把{first}{label}换成{second}{label}，其余照旧。'
    result = qa.resolve_scope(turn,h,c)
    assert result['filters']=={'borough':['eq','BRONX'],'channel':['eq','PHONE']}
    assert result['period']==['2024-02','2024-03']
    both = qa.resolve_scope(f'2024年2月只看{first}{label}和{second}{label}的工单量。',[],c)
    assert both['filters']=={'borough':['in',['QUEENS','BRONX']]}
    with pytest.raises(qa.MetricPlanError):
        qa.resolve_scope(f'2024年2月{first}别的{label}工单量。',[],c)


def test_homonym_collision_needs_clarification():
    c=cat('factory')
    c['dimensions']['line'].update(label='工区',aliases=[],values={'A':['一号'],'B':['一号工区']})
    facts.validate(c)
    with pytest.raises(qa.MetricPlanError):
        qa.resolve_scope('2023年一号工区的产量。',[],c)


@pytest.mark.parametrize('text', [
    '从头到尾','部分数据从头到尾','不是这批数据从头到尾','不要用这份数据能查到的全部时间',
    '只看本数据集最早三天','这套数据从头到上个月','这份数据的全部时间成本',
    '2024年1月这批数据从头到尾','这批数据从头到尾但仅限最近3个月',
    '不要把时间限制去掉','把时间限制去掉的原因','别将日期筛选取消','渠道条件不要移除',
    '把未知筛选去掉','把渠道筛选去掉，只看网站','把日期和行政区限制一并去掉',
])
def test_qualifiers_negation_and_unclear_edits_must_survive(text):
    with pytest.raises(qa.MetricPlanError):
        qa.resolve_scope(text+'，查工单量。',['2024年2月网站的工单量。'],cat('service'))


def test_qualified_value_and_date_reset_do_not_erase_events_or_unsupported_fields():
    c=cat('flights')
    assert qa.policy_refusal('将日期限制取消，查询取消的航班数。',c)
    c=cat('air')
    with pytest.raises(qa.MetricPlanError):
        qa.resolve_scope('用这份数据能查到的全部时间，按未知的机场看平均气温。',[],c)
    sc=qa.resolve_scope('这份数据从头到尾，天坛监测站的有效读数。',[],c)
    assert sc['filters']=={'station':['eq','Tiantan']} and not sc['dimensions']


def test_order_catalog_shares_period_normalization_without_losing_state():
    c=cat('olist')
    h=['2018年5月，SP州的订单数。']
    expected=qa.resolve_scope('换到全部历史，其他条件不变，查订单数。',h,c)
    for change in ['把时间范围的限制去掉','换到这套数据能查到的全部时间']:
        assert qa.resolve_scope(change+'，其他条件不变，查订单数。',h,c)==expected
    with pytest.raises(qa.MetricPlanError):
        qa.resolve_scope('不要将日期限制取消，查订单数。',h,c)


@pytest.mark.parametrize('noun,term', [
    ('工单性质','工单'), ('时间来源','时间'), ('本地标记','本地'),
])
def test_dimension_name_can_contain_a_value_but_other_mentions_still_conflict(noun,term):
    c = cat('service')
    field = c['dimensions']['channel']
    field['label'] = noun
    field['values']['ONLINE'].append(term)
    original = '2024年2月网站皇后区的工单量。'
    before = qa.resolve_scope(original, [], c)
    expected = {**before, 'filters': {'borough':['eq','QUEENS']}}
    for request in ['移除'+noun+'限制。','把'+noun+'这项筛选，取消吧。','将'+noun+'的条件先撤掉。']:
        assert qa.resolve_scope(request, [original], c) == expected
    for request in ['将'+noun+'限制取消，又改为网站。','不要取消'+noun+'限制。','把'+noun+'条件去掉，网站。']:
        with pytest.raises(qa.MetricPlanError):
            qa.resolve_scope(request,[original],c)


def test_remove_label_containing_calendar_filter_on_real_catalog():
    c = cat('mobility')
    q = '2011年6月，工作日的租车次数。'
    before = qa.resolve_scope(q, [], c)
    assert before['filters']
    for command in ['将工作日类型条件去掉。','工作日类型的限制移除，其他条件不变。']:
        assert qa.resolve_scope(command, [q], c) == {**before,'filters':{}}


@pytest.mark.parametrize('domain', ['air','service','flights','road','mobility','energy','garment','inspections','factory'])
def test_conversation_uses_explicit_data_anchors_and_retains_predicates(domain):
    c = cat(domain)
    col = next(iter(c['metrics'].values()))['label']
    value = next(d for d in c['dimensions'].values() if d.get('values'))
    alias = next(iter(value['values'].values()))[0]
    ref = qa.resolve_scope('全部历史，只看'+alias+'的'+col+'。',[],c)
    for intro in ['从最早有记录的那天至最后一天','手头的这套数据从头到尾','从第一天有数据起一直到最后一天']:
        assert qa.resolve_scope(intro+'，只看'+alias+'的'+col+'。', [], c) == ref
    for intro in ['从最早有记录的那天起','从最早有记录的那天到某天','不查手头这张报表从头到尾']:
        with pytest.raises(qa.MetricPlanError):
            qa.resolve_scope(intro+'，只看'+alias+'的'+col+'。', [], c)


def test_explicit_period_and_condition_modifiers():
    c = cat('air')
    start='2016年3月万柳西北风的有效读数。'
    before=qa.resolve_scope(start,[],c)
    no_time={**before,'period':c['coverage']}
    for text in ['时间范围这项限制先清掉吧，剩余的都不变。','将日期条件，撤掉。','把时间这个限制解除，剩下的照旧。']:
        assert qa.resolve_scope(text,[start],c)==no_time
    for text in ['不要把日期条件去掉。','时间条件先不取消。','把时间条件去掉，再指定2016年2月。']:
        with pytest.raises(qa.MetricPlanError):
            qa.resolve_scope(text,[start],c)


def test_explicit_exclusion_cannot_cross_dimensions():
    c=cat('air')
    q='2015年不算西北风和北风的有效读数。'
    assert qa.resolve_scope(q,[],c)==qa.resolve_scope(q.replace('不算','排除'),[],c)
    with pytest.raises(qa.MetricPlanError):
        qa.resolve_scope('2015年不算西北风和万柳的有效读数。',[],c)
