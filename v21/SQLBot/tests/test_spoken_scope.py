"""Conversational scope contracts across catalogs. No external service needed."""
import json
from pathlib import Path

import pytest

from apps.db import metric_query as api

ROOT = Path(__file__).resolve().parents[1] / 'backend/business_profiles'


def profile(name):
    return json.loads((ROOT / f'{name}-v1.json').read_text('utf8'))['metric_catalog']


@pytest.mark.parametrize('name,question,history,filters,measures', [
    ('flights', '取消出发机场限制，其他条件不变，只看平均起飞延误，保留两位小数。',
     ['2013年3月EWR的UA航班数。'], {'carrier':['eq','UA']}, ['mean_dep']),
    ('flights', '2013年6月LGA从早上七点到十点计划起飞的航班有几班？', [],
     {'origin':['eq','LGA'],'hour':['between',7,10]}, ['flights']),
    ('energy', '2008年全年夜里零点到清晨五点，厨房一共用了多少电？', [],
     {'hour':['between',0,5]}, ['kitchen']),
    ('mobility','2011年10月份，工作日早上7点至9点合计租了多少次车？', [],
     {'calendar':['eq','1'],'hour':['between',7,9]}, ['rides']),
])
def test_spoken_scope(name,question,history,filters,measures):
    cat=profile(name)
    assert api.policy_refusal(question,cat) is None
    sc=api.resolve_scope(question,history,cat)
    assert sc['filters']==filters and sc['metrics']==measures and not sc['dimensions']


@pytest.mark.parametrize('span,start,end', [
    ('凌晨零点至早上六点',0,6), ('午后一点到三点',13,15), ('晚上七点到九点',19,21),
    ('上午十一点至下午两点',11,14), ('中午十二点到下午四点',12,16),
    ('十五时至二十三时',15,23), ('下午3点至5点',15,17), ('早晨七点到10点',7,10),
    ('晚上八点到二十二点',20,22), ('夜里零点到清晨5点',0,5),('下午两点到五点之间',14,17)
])
def test_hour_slots_not_substrings_of_dates(span,start,end):
    cat=profile('energy')
    sc=api.resolve_scope('2008年2月29日'+span+'的平均电压。',[],cat)
    assert sc['period']==['2008-02-29','2008-03-01']
    assert sc['filters']=={'hour':['between',start,end]}


@pytest.mark.parametrize('phrase', [
    '凌晨三点半','晚上十一点到次日两点','二十四点','三十点','八点到四点',
    '9点以前','早上18点','早上七点四十','十一点与十二点','晚上九点以后','下午零点',
    '下午二点到早上八点','三点到五点之间或七点','十点左右','早晚高峰','早上七点半到九点半',
    '昨晚三点','晚上十二点','凌晨12点','下午三点到上午五点','下午两点至四点半','8:30到10:00','十点到零点',
])
def test_no_silent_range_widening(phrase):
    with pytest.raises(api.MetricPlanError):
        api.resolve_scope('2012年5月'+phrase+'的租车次数',[],profile('mobility'))


def test_hour_change_is_typed_and_retains_unrelated_filters():
    sc=api.resolve_scope('改看下午两点到四点的会员租车占比。',['2012年8月工作日早上8点租车次数。'],profile('mobility'))
    assert sc['filters']=={'calendar':['eq','1'],'hour':['between',14,16]}


@pytest.mark.parametrize('name,q,metric',[
    ('mobility','2011年暑假租了几次车？',None),
    ('mobility','2012年2月租了几次车？','rides'),
    ('energy','2009年洗衣房用了多少电？','laundry'),
    ('energy','2009年厨房用了多少水？',None),
    ('flights','2013年航班有多少人？',None),
    ('flights','2013年取消的航班有几班？',None),
    ('flights','2013年取消出发机场限制，统计取消航班数。',None),
    ('flights','2013年取消航班限制，查航班数。',None),
    ('flights','2013年起飞时段为10的航班数。','flights'),
])
def test_count_and_quantity_preserve_object(name,q,metric):
    if metric is None:
        with pytest.raises(api.MetricPlanError):
            api.resolve_scope(q,[],profile(name))
    else:
        assert api.resolve_scope(q,[],profile(name))['metrics']==[metric]


def test_filter_clear_scoped_to_the_declared_dimension():
    c=profile('flights')
    prior=['2013年6月LGA的DL计划航班数。']
    sc=api.resolve_scope('撤销航司筛选，其他不变，只看延误率。',prior,c)
    assert sc['filters']=={'origin':['eq','LGA']}
    for q in ['取消出发机场限制且只看EWR的航班数。','取消机场天气筛选的计划航班数。']:
        with pytest.raises(api.MetricPlanError):
            api.resolve_scope(q,prior,c)


def test_model_cannot_add_old_fields_or_replace_multiple_aggregates():
    c=profile('mobility')
    for q,h,bad in [
        ('只看8点，其他条件不变，租车量和会员占比是多少？保留两位小数。',
         ['2012年11月工作日17点临时租车量。'],['casual','member_share']),
        ('请给出全部历史的租车量、观测天数、日均骑行量，保留四位小数。',[],
         ['daily_rides','observed_days','daily_rides'])
    ]:
        sc=api.resolve_scope(q,h,c)
        msg=api.planner_task(q,h,c,sc)
        assert not msg.get('recent_user_questions')
        assert len(msg['output_terms'])==len(bad)
        with pytest.raises(api.MetricPlanError):
            api.parse_plan(json.dumps({'metrics':bad,'dimensions':[]}),c,sc)


def test_repair_distinguishes_missing_and_extra_fields_from_catalog():
    c=profile('flights')
    sc=api.resolve_scope('2013年1月按航空公司统计目的机场数和平均航距。',[],c)
    for field,incorrect,unexpected,missing in [
        ('metrics',['flights','dist_avg'],'flights','markets'),
        ('dimensions',['origin'],'origin','carrier'),
    ]:
        raw={'metrics':['markets','dist_avg'],'dimensions':['carrier'],field:incorrect}
        with pytest.raises(api.MetricPlanError) as failure:
            api.parse_plan(json.dumps(raw),c,sc)
        msg=str(failure.value)
        assert field in msg and unexpected in msg and missing in msg
        assert 'dist_avg' not in msg and sc['metrics']==['markets','dist_avg']
    bad='__not_a_catalog_field__'
    with pytest.raises(api.MetricPlanError) as failure:
        api.parse_plan(json.dumps({'metrics':[bad]}),c,sc)
    assert bad not in str(failure.value)
