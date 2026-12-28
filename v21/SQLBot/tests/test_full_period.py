"""Whole-coverage requests must be explicit and must never widen other filters."""
import json
from pathlib import Path

import pytest
from apps.db import metric_query as api

ROOT = Path(__file__).resolve().parents[1]


def catalog(domain):
    folder = 'tools' if domain == 'olist' else 'backend'
    name = 'olist' if domain == 'olist' else domain + '-v1'
    return json.loads((ROOT/folder/'business_profiles'/(name+'.json')).read_text('utf8'))['metric_catalog']


@pytest.mark.parametrize('domain', ['air', 'energy', 'factory', 'mobility', 'flights', 'service', 'inspections'])
@pytest.mark.parametrize('phrase', [
    '全部可用数据', '所有的可用数据', '全部已有的数据', '所有现有数据', '完整的可查数据',
    '全部历史数据', '所有可用的历史数据', '整个数据期', '整个统计周期', '全部数据期间',
    '完整的时间范围', '整个数据覆盖期', '整个数据覆盖的时间段', '所有有记录的日期',
    '从有记录以来', '自有记录以来', '从最早记录到最新记录', '从第一条记录到最后一条记录',
    '从最早一天到最后一天', '整个可用时间范围', '从数据开始一直到结束', '不限定日期范围', '时间范围不限', '全时段',
])
def test_explicit_coverage_uses_exact_domain_edges(domain, phrase):
    c = catalog(domain)
    name = next(iter(c['metrics'].values()))['label']
    expected = api.resolve_scope('全部历史，'+name+'。', [], c)
    assert expected['period'] == c['coverage']
    assert api.resolve_scope(phrase+'，'+name+'。', [], c) == expected


@pytest.mark.parametrize('phrase', [
    '全部', '所有站点', '全部有效数据', '所有有效记录', '可用数据', '所有可用站点',
    '最近所有可用数据', '最早一天', '从有记录到2016年', '自有记录起至2016年', '有记录到2015年2月', '从第一条记录到今年',
    '不看全部可用数据', '并非所有可用数据', '除了全部历史数据', '不要全时段', '时间范围不限于周末',
    '全时段以外', '全时段或2016年', '全部可用数据中最近3个月', '2015年全部可用数据',
    '截至全部可用数据', '2014年之前所有可用数据', '2016年1月到全部历史',
    '所有可用数据不含缺测', '自有记录以来月末', '全部数据覆盖期的最后一天',
])
def test_incomplete_ambiguous_or_conflicting_time_does_not_open_the_table(phrase):
    with pytest.raises(api.MetricPlanError):
        api.resolve_scope(phrase+'，观测记录数。', [], catalog('air'))


@pytest.mark.parametrize('change', ['改成整个覆盖期', '换成所有可用数据', '改为全部可用历史数据',
                                     '取消日期限制', '去掉时间范围限制', '时间不限'])
def test_time_only_edit_and_undo_do_not_erase_station_or_wind(change):
    c = catalog('air')
    start = '2015年2月，西北风，只看天坛和古城的有效读数。'
    before = api.resolve_scope(start, [], c)
    after = api.resolve_scope(change+'。', [start], c)
    assert before['filters'] == {'station':['in',['Tiantan','Gucheng']], 'wind':['eq','NW']}
    assert after == {**before, 'period':c['coverage']}
    assert api.resolve_scope('撤销上轮修改。', [start,change+'。'], c) == before
    assert api.resolve_scope('恢复上次有效条件。', [start,change+'。','改为2015年2月30号。'], c) == after


def test_new_topic_has_fresh_filters_and_a_full_period_cannot_anchor_a_month():
    c = catalog('service')
    start = '2024年1月网站的工单量。'
    full = '新问题，所有可用的数据，按月统计工单量。'
    actual = api.resolve_scope(full, [start], c)
    assert actual['period'] == c['coverage'] and actual['dimensions'] == ['month']
    assert actual['filters'] == {}
    with pytest.raises(api.MetricPlanError):
        api.resolve_scope('下个月呢？', [start, full], c)


@pytest.mark.parametrize('phrase', ['全部可用的数据','整个数据覆盖期','日期不限','从最早记录到最新记录'])
def test_order_catalog_uses_the_same_time_language_in_replay(phrase):
    c = catalog('olist')
    h = ['2018年6月，SP州的订单数。']
    request = '换到'+phrase+'，其他条件不变，查订单数。'
    expected = api.resolve_scope('换到全部历史，其他条件不变，查订单数。', h, c)
    assert expected['period'] is None and expected['state'] == 'SP'
    assert api.resolve_scope(request, h, c) == expected
    assert api.resolve_scope('继续查订单数。', h+[request], c)['period'] is None


def test_all_records_and_date_window_cannot_be_combined_in_order_catalog():
    with pytest.raises(api.MetricPlanError):
        api.resolve_scope('2018年1月，全部可用数据，按州统计订单数。', [], catalog('olist'))


@pytest.mark.parametrize('command', ['取消日期限制','取消时间范围限制','取消日期的限制'])
def test_date_reset_cannot_trigger_an_unavailable_business_event(command):
    c = catalog('flights')
    previous = '2013年2月，EWR的计划航班数。'
    start = api.resolve_scope(previous, [], c)
    assert api.policy_refusal(command, c) is None
    assert api.resolve_scope(command, [previous], c) == {**start, 'period':c['coverage']}
    for question in (command+'，查取消航班数。', '2013年2月航空公司取消的计划航班数。'):
        assert api.policy_refusal(question, c)
        with pytest.raises(api.MetricPlanError):
            api.resolve_scope(question, [previous], c)


def test_date_command_is_not_a_license_to_clear_other_conditions():
    c = catalog('service')
    c['unavailable']['not_available'] = dict(words=['去掉'], message='未接入该业务事件。')
    assert api.policy_refusal('去掉日期限制，查工单量。', c) is None
    assert api.policy_refusal('去掉日期限制，另查去掉的工单量。', c)
