"""Check modifier binding and edit scope independently of the plan proposer."""
from pathlib import Path
import json

import pytest

from apps.db import metric_query as api


def catalog(domain):
    p = Path(__file__).resolve().parents[1] / 'backend/business_profiles' / f'{domain}-v1.json'
    return json.loads(p.read_bytes())['metric_catalog']


def ask(domain, text, *history):
    return api.resolve_scope(text, list(history), catalog(domain))


@pytest.mark.parametrize('prefix', ['针对已有数据，', '就现有记录而言，', '对于当前的数据，'])
def test_row_preface_neither_resets_period_nor_drops_predicates(prefix):
    s = ask('road', prefix+'2015年3月，周五下午两点的总车流量。')
    assert s['period'] == ['2015-03', '2015-04']
    assert s['filters'] == {'weekday': ['eq', 'Friday'], 'hour': ['eq', 14]}
    assert s['metrics'] == ['total']


def test_display_unit_is_licensed_by_immediately_bound_measure():
    cat = catalog('service')
    cat['metrics']['mean_minutes']['units'] = ['分钟']
    s = api.resolve_scope('2024年1月，平均办结时长为多少分钟？', [], cat)
    assert s['metrics'] == ['mean_minutes']
    for suffix in ('工单量有多少分钟？', '平均办结时长多少小时？', '平均办结时长不足30分钟。'):
        with pytest.raises(api.MetricPlanError):
            api.resolve_scope('2024年1月，'+suffix, [], cat)


def test_catalog_native_unit_does_not_request_a_conversion():
    s = ask('steel', '2018年7月中载的单次最大用电量有多少千瓦时？')
    assert s['metrics'] == ['peak']
    assert s['filters'] == {'load_band': ['eq', 'Medium_Load']}


@pytest.mark.parametrize('text,condition', [
    ('把网站排除后，剩余的工单量', ['ne','ONLINE']),
    ('将网站和电话剔除之后，看其余的工单量', ['not_in',['ONLINE','PHONE']]),
    ('网站排除掉后，剩下的工单量', ['ne','ONLINE']),
])
def test_inverted_exclusion_does_not_remove_other_filters(text, condition):
    s = ask('service', text, '2024年2月，皇后区工单量。')
    assert s['filters'] == {'borough':['eq','QUEENS'], 'channel':condition}
    assert s['period'] == ['2024-02','2024-03']


@pytest.mark.parametrize('text,order', [
    ('按日期找出办结量最少的三天', ['finished',False]),
    ('按日期选出工单量最高的三天', ['tickets',True]),
])
def test_rank_binds_to_repeated_measure_without_reordering_projection(text, order):
    s = ask('service', '2024年1月，工单量和办结量，'+text)
    assert s['dimensions'] == ['day'] and s['metrics'] == ['tickets','finished']
    assert s['order'] == order and s['top'] == 3


@pytest.mark.parametrize('edit', [
    '仅保留行政区这一条限制，改查办结量。', '只保留皇后区那一项筛选条件，改看办结量。',
    '仅保留皇后区这一个条件，改看办结量。',
])
def test_only_retain_removes_other_predicates_but_preserves_dates_and_undo(edit):
    h = '2024年1月，皇后区网站工单量。'
    s = ask('service', edit, h)
    assert s['filters'] == {'borough':['eq','QUEENS']}
    assert s['period'] == ['2024-01','2024-02'] and s['metrics'] == ['finished']
    restored = ask('service', '撤销上轮修改。', h, edit)
    assert restored['filters'] == {'borough':['eq','QUEENS'], 'channel':['eq','ONLINE']}
    assert restored['metrics'] == ['tickets']


def test_remove_weekday_does_not_remove_adjacent_hour_or_weather():
    s = ask('road', '星期这一项筛选撤掉，其他条件不变，按日期看。',
            '2017年5月，晴天星期二下午三点到四点的总车流量。')
    assert s['filters'] == {'weather':['eq','Clear'], 'hour':['between',15,16]}
    assert s['dimensions'] == ['day'] and s['metrics'] == ['total']


@pytest.mark.parametrize('step,expected', [
    ('再往前推一个月', ['2023-12','2024-01']),
    ('向后移1个月', ['2024-02','2024-03']),
])
def test_relative_change_is_anchored_to_latest_turn(step, expected):
    s = ask('service', step+'，行政区和受理渠道保持不变。',
            '2024年2月，皇后区网站工单量。', '上个月呢？')
    assert s['period'] == expected
    assert s['filters'] == {'borough':['eq','QUEENS'], 'channel':['eq','ONLINE']}


@pytest.mark.parametrize('text', [
    '将皇后区和网站排除后，统计工单量。', '把网站排除后，仍然只看网站的工单量。',
    '把网站和未知来源剔除后，工单量。', '排除网站剔除后，剩余的工单量。',
    '把网站或电话剔除后，看工单量。', '把网站取消后，工单量。',
    '对于现有的重点工单，统计工单量。', '就最新记录而言，统计工单量。',
    '按行政区找出工单量最高的三天。', '按日期找出工单量和办结量最高的三天。',
    '只保留网站这一项条件。', '皇后区不变，改成曼哈顿。', '受理渠道不变，改查办结量。',
    '行政区不变，取消行政区筛选。', '日期不变，再往后推一个月。',
    '向后移两个月，行政区照旧。', '往前推一个月，再往后推一个月。',
    '只改日期，往后推一个月，把皇后区剔除后查工单量。',
])
def test_dont_guess_about_ambiguous_or_contradictory_edits(text):
    with pytest.raises(api.MetricPlanError):
        ask('service', text, '2024年1月皇后区工单量。')


@pytest.mark.parametrize('text', [
    '2015年，星期一上午18点的总车流量。', '2016年，周三下午三点半的总车流量。',
    '2015年，周四凌晨12点的总车流量。', '2014年，周二晚上九点到上午十点总车流量。',
])
def test_weekday_prefix_does_not_weaken_clock_constraints(text):
    with pytest.raises(api.MetricPlanError):
        ask('road', text)


@pytest.mark.parametrize('history,expected', [
    ('2024年1月，皇后区只看网站和电话的工单量。', ['eq', 'PHONE']),
    ('2024年1月，皇后区排除电话的工单量。', ['not_in', ['PHONE', 'ONLINE']]),
])
def test_postfix_subtraction_must_never_expand_a_prior_selection(history,expected):
    s = ask('service','把网站剔除后，剩下的办结量呢？',history)
    assert s['filters'] == {'borough':['eq','QUEENS'], 'channel':expected}
    assert s['metrics'] == ['finished']


def test_depleting_the_last_member_requires_clarification():
    with pytest.raises(api.MetricPlanError):
        ask('service','把网站剔除后，剩下的办结量呢？','2024年1月，皇后区网站工单量。')


def test_only_retention_without_a_base_is_not_a_new_equality():
    with pytest.raises(api.MetricPlanError):
        ask('service','2024年1月，网站不变，统计工单量。')


@pytest.mark.parametrize('units', ['秒', [], [None], [' 秒'], ['']])
def test_native_units_are_explicit_nonempty_catalog_tokens(units):
    from apps.db import fact_metrics
    cat = catalog('service')
    cat['metrics']['mean_minutes']['units'] = units
    with pytest.raises(api.MetricPlanError):
        fact_metrics.validate(cat)
