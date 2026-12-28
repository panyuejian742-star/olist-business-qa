"""Behavior of scoped conversational edits across unrelated fact schemas."""
import json
from pathlib import Path

import pytest

from apps.db import metric_query as api


def catalog(domain):
    path = Path(__file__).resolve().parents[1] / 'backend/business_profiles' / f'{domain}-v1.json'
    return json.loads(path.read_bytes())['metric_catalog']


def ask(domain, sentence, *history):
    return api.resolve_scope(sentence, list(history), catalog(domain))


@pytest.mark.parametrize('preface', [
    '就这批数据而言，从头至尾', '关于已有记录，从头一直到尾',
    '针对现有的报表，从头到尾', '从本批记录来看，整个时间范围',
])
def test_explicit_snapshot_binds_adjacent_coverage(preface):
    s = ask('air', preface+'万柳的观测记录数。')
    assert s['period'] == ['2013-03-01','2017-03-01']
    assert s['filters'] == {'station':['eq','Wanliu']}
    assert s['metrics'] == ['samples']


@pytest.mark.parametrize('prefix', ['先把', '请先将', '首先把'])
def test_sequence_word_attaches_to_exclusion(prefix):
    s = ask('road', f'2017年，{prefix}雨天和雪天剔除后，剩下的按星期统计总车流量。')
    assert s['filters'] == {'weather':['not_in',['Rain','Snow']]}
    assert s['dimensions'] == ['weekday'] and s['metrics'] == ['total']


@pytest.mark.parametrize('domain,period,metric,adjective,measure,desc', [
    ('road','2017年','最大小时车流量','最高','peak',True),
    ('road','2017年','最小小时车流量','最低','trough',False),
    ('energy','2008年','最低电压','最小','low_voltage',False),
    ('air','2015年','细颗粒物峰值','最大','peak',True),
])
def test_degree_selects_order_on_an_extreme_without_changing_the_measure(domain,period,metric,adjective,measure,desc):
    s = ask(domain, f'{period}，按月份统计{adjective}的{metric}，取前4名。')
    assert s['metrics'] == [measure] and s['dimensions'] == ['month']
    assert s['order'] == [measure,desc] and s['top'] == 4


H = '2024年2月，皇后区网站已关闭的工单量。'


@pytest.mark.parametrize('edit', [
    '时间和受理渠道都不动，行政区这项筛选撤掉，按行政区查看。',
    '取消行政区筛选，日期与渠道均保持不变，按行政区查看。',
    '按行政区查看，行政区限制去掉，保留时间和网站这项条件。',
    '日期、受理渠道一并保留，移除行政区限制，按行政区查看。',
])
def test_keep_is_conjunctive_and_disjoint_edits_commute(edit):
    s = ask('service', edit, H)
    assert s['period'] == ['2024-02','2024-03']
    assert s['filters'] == {'channel':['eq','ONLINE'],'state_code':['eq','Closed']}
    assert s['dimensions'] == ['borough'] and s['metrics'] == ['tickets']


@pytest.mark.parametrize('edit', [
    '只保留行政区和渠道这两项条件，改看办结量。',
    '仅保留皇后区、网站这2项筛选，改查办结量。',
    '行政区和受理渠道这两个条件只保留，改看办结量。',
])
def test_explicit_subset_has_one_shared_scope(edit):
    s = ask('service', edit, H)
    assert s['filters'] == {'borough':['eq','QUEENS'],'channel':['eq','ONLINE']}
    assert s['metrics'] == ['finished'] and s['period'] == ['2024-02','2024-03']


@pytest.mark.parametrize('edit', [
    '渠道和行政区都取消限制，改查办结量。',
    '一起去掉行政区和渠道这两项条件，改查办结量。',
    '受理渠道和行政区的筛选都撤掉，改查办结量。',
])
def test_remove_multi_target_command_without_losing_other_filters(edit):
    s = ask('service', edit, H)
    assert s['filters'] == {'state_code':['eq','Closed']}
    assert s['metrics'] == ['finished']


@pytest.mark.parametrize('verb', ['撤回上一次更改', '撤销前一轮的调整', '请撤销上1次修改', '撤销刚刚的修改'])
def test_undo_restores_one_snapshot_then_rebinds_remaining_edits(verb):
    s = ask('service', verb+'，把网站换成电话，行政区和日期都不变。',
            H, '只保留行政区这项条件，改查办结量。')
    assert s['period'] == ['2024-02','2024-03']
    assert s['metrics'] == ['tickets']
    assert s['filters'] == {'borough':['eq','QUEENS'],'channel':['eq','PHONE'],'state_code':['eq','Closed']}


def test_bound_name_may_itself_contain_a_conjunction():
    cat = catalog('service')
    cat['dimensions']['channel']['aliases'].append('提交与接收渠道')
    s = api.resolve_scope('只保留行政区和提交与接收渠道这两项条件，改查办结量。',[H],cat)
    assert s['filters'] == {'borough':['eq','QUEENS'],'channel':['eq','ONLINE']}


@pytest.mark.parametrize('edit', [
    '只保留行政区和受理渠道这三项条件。','只保留网站和渠道这两项条件。',
    '日期和行政区都不变，日期改到2024年1月。','行政区和渠道都不动，改成曼哈顿。',
    '保留行政区和渠道，去掉渠道和工单状态的筛选。','取消行政区和不存在的条件。',
    '只保留受理渠道，行政区和受理渠道都取消限制。','受理渠道或行政区保持不变。',
    '撤销前两轮修改。','把上一次修改的记录删掉。','不要撤销上一次修改。',
    '只保留行政区这一项限制，改成电话。','把网站和皇后区先剔除，统计工单量。',
    '去掉行政区和渠道这两项限制，保留受理渠道。','日期不动，改成全部历史。',
    '只保留受理渠道，改查工单量，按未知字段分组。',
])
def test_ambiguous_edits_never_fall_back_to_a_wider_sum(edit):
    with pytest.raises(api.MetricPlanError):
        ask('service', edit,H,'改查办结量。')


@pytest.mark.parametrize('sentence', [
    '从头到尾的总车流量。','就部分记录来看，从头到尾总车流量。','就本批记录来看，不要从头到尾统计总车流量。',
    '就现有数据而言，从头到尾只限2017年统计总车流量。','2017年，按月份统计最高的最小小时车流量，取前3名。',
    '2017年，按月份统计最低的最大小时车流量，取前3名。','2017年，按月份统计最小的最小小时车流量，降序取前3名。',
    '2017年，按月份统计最高的最大小时车流量和总车流量，取前3名。',
    '2017年，先不排除雨天，统计总车流量。','2017年，只看先前的总车流量。',
])
def test_modifiers_are_not_globally_ignored(sentence):
    with pytest.raises(api.MetricPlanError):
        ask('road',sentence)


@pytest.mark.parametrize('edit', [
    '撤回前一轮的修改，改查2024年1月的办结量。',
    '撤销上次调整，2024年1月，统计办结量。',
    '撤销前一次修改，查2024年1月办结量。',
])
def test_explicit_restore_keeps_predicates_across_a_new_period(edit):
    s = ask('service',edit,H,'移除渠道限制，改看办结量。')
    assert s['period']==['2024-01','2024-02']
    assert s['metrics']==['finished']
    assert s['filters']==ask('service',H)['filters']


def test_restore_still_allows_targeted_filter_removal():
    s = ask('service','撤销上次修改，2024年1月，去掉行政区限制。',H,'把网站换成电话。')
    assert s['filters']=={'channel':['eq','ONLINE'],'state_code':['eq','Closed']}


@pytest.mark.parametrize('edit', [
    '月份和渠道都保持不变，行政区限制拿掉，改查办结量。',
    '时间不变，受理渠道仍保留，去掉行政区限制，统计办结量。',
    '月份及渠道照旧，移除行政区限制，改看办结量。',
])
def test_preserving_a_month_requires_a_matching_period(edit):
    s = ask('service', edit,H)
    assert s['filters']=={'channel':['eq','ONLINE'],'state_code':['eq','Closed']}
    assert s['metrics']==['finished'] and s['period']==['2024-02','2024-03']
    with pytest.raises(api.MetricPlanError):
        if '月份' in edit:
            ask('service',edit,H.replace('2月',''))
        else:
            ask('service',edit+'日期改到2024年1月。',H)


@pytest.mark.parametrize('edit', [
    '请把行政区和受理渠道两项限制一起取消。', '去掉行政区与受理渠道2项筛选。',
])
def test_counted_target_list_needs_no_demonstrative(edit):
    assert ask('service',edit,H)['filters']=={'state_code':['eq','Closed']}
    with pytest.raises(api.MetricPlanError):
        ask('service',edit.replace('两','三').replace('2','3'),H)


@pytest.mark.parametrize('intro', ['找一下','选出','汇总','找出'])
def test_query_verb_does_not_override_catalog_terms(intro):
    s=ask('road',intro+'2017年的雨天总车流量。')
    assert s['filters']=={'weather':['eq','Rain']} and s['metrics']==['total']
    with pytest.raises(api.MetricPlanError):
        ask('road',intro+'2017年的未来总车流量。')


@pytest.mark.parametrize('request_text', ['时间向前移一个月。','往前再推一个月。','日期向前移动1个月。'])
def test_temporal_modifier_is_local_to_a_unit_month(request_text):
    assert ask('service',request_text,H)['period']==['2024-01','2024-02']
    with pytest.raises(api.MetricPlanError):
        ask('service','关闭'+request_text,H)


def test_a_filter_edit_is_distinct_from_an_unavailable_business_event():
    base = '2013年3月，EWR，9E，计划航班数。'
    command = '取消出发机场与航空公司两项筛选，'
    assert ask('flights', command+'查计划航班数。',base)['filters']=={}
    for text in (command+'查取消航班数。', '取消出发机场与未知字段两项限制，查计划航班数。'):
        with pytest.raises(api.MetricPlanError):
            ask('flights',text,base)
    with pytest.raises(api.MetricPlanError):
        ask('flights',command+'查计划航班数。','2013年3月，9E，计划航班数。')


@pytest.mark.parametrize('join', ['和','以及','与','、'])
def test_shared_rank_degree_does_not_pick_the_last_measure(join):
    with pytest.raises(api.MetricPlanError):
        ask('service',f'2024年3月，按行政区选出办结量{join}工单量最高的三个行政区。')
    scope=ask('service',f'2024年3月，按行政区统计办结量{join}工单量，按办结量降序取前三名。')
    assert scope['order']==['finished',True] and scope['top']==3
    assert scope['metrics']==['finished','tickets']


@pytest.mark.parametrize('missing', ['按办结时间','按关闭日期'])
def test_sort_instruction_does_not_hide_an_unavailable_time_axis(missing):
    with pytest.raises(api.MetricPlanError):
        ask('service',f'2024年3月，{missing}统计办结量，按办结量降序取前三名。')
