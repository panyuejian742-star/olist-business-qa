"""Semantic equivalence and refusal boundaries across independent fact catalogs."""
from pathlib import Path
import json

import pytest
from apps.db import metric_query as api


def query(domain, text, *history):
    path = Path(__file__).resolve().parents[1]/'backend/business_profiles'/f'{domain}-v1.json'
    cat = json.loads(path.read_text('utf8'))['metric_catalog']
    return api.resolve_scope(text, list(history), cat)


@pytest.mark.parametrize('domain,field,value,measure', [
    ('service','行政区','曼哈顿','工单量'),
    ('air','监测站','万柳','有效读数'),
    ('inspections','场所类型','餐馆','检查单量'),
    ('garment','部门','缝制部','生产记录数'),
])
def test_bounded_rank_composition(domain,field,value,measure):
    base = f'全部历史，按{field}统计{measure}。'
    ref = query(domain, base)
    key = ref['metrics'][0]
    desc = {**ref, 'order':[key,True], 'top':4}
    asc = {**ref, 'order':[key,False], 'top':4}
    assert query(domain,f'所有可用数据，按{field}，哪四个{field}的{measure}最多？') == desc
    assert query(domain,f'{measure}，按{field}找出前四个{field}，全部可用数据都算上。') == desc
    assert query(domain,f'全时段，按{field}查{measure}，取最低的四个。') == asc
    assert query(domain,f'整个覆盖期，按{field}帮我排一下{measure}最多的前4名。') == desc
    assert query(domain,f'拿这批数据从头到尾，给我看{value}{field}下的{measure}。') == query(domain,f'全部历史，{value}的{measure}。')


@pytest.mark.parametrize('domain,request_text,canonical', [
    ('air','2016年，一共记录了多少条观测记录？有效读数也列一下。','2016年，观测记录数和有效读数。'),
    ('inspections','全部现有数据，记了几份检查记录？','全部历史，检查单量。'),
    ('air','2015年与2016年，逐年统计细颗粒物均值，均值保留两位小数。','2015年至2016年，按年份统计细颗粒物均值，保留两位小数。'),
    ('inspections','2022年和2023年这两年合起来，给我看检查单量。','2022年到2023年，检查单量。'),
    ('factory','2024年1月，一线和二线的产量合计。','2024年1月，只看一线和二线的产量。'),
    ('service','2024年1月，网站和电话，按受理渠道对比办结率。','2024年1月，只看网站和电话，按受理渠道看办结率。'),
])
def test_explicit_operation_disambiguates_row_or_axis(domain, request_text, canonical):
    assert query(domain,request_text)==query(domain,canonical)


@pytest.mark.parametrize('domain,initial,keep,metric,field', [
    ('air','2015年4月万柳西北风的有效读数。','万柳','有效读数','监测站'),
    ('service','2024年1月皇后区网站工单量。','皇后区','工单量','行政区'),
    ('garment','2015年1月缝制部周五的达标率。','缝制部','达标率','部门'),
])
def test_subset_undo_and_preservation(domain,initial,keep,metric,field):
    old = query(domain,initial)
    subset = f'只保留{keep}这项条件，其余不变。'
    reduced = query(domain,subset,initial)
    assert len(old['filters'])==2 and len(reduced['filters'])==1
    assert reduced['period']==old['period'] and reduced['metrics']==old['metrics']
    assert reduced==query(domain,f'只保留{field}的筛选。',initial)
    assert query(domain,'撤销上轮修改。',initial,subset)==old
    assert query(domain,'只改日期，换成全部历史。',initial)['filters']==old['filters']
    assert query(domain,'日期范围别卡着了。',initial)==query(domain,'取消时间限制。',initial)
    assert query(domain,f'按月份分组，日期和{field}保留。',initial)==query(domain,'按月份分组，其他条件不变。',initial)


def test_month_edits_require_a_single_anchor():
    h='2015年6月，万柳西北风的有效读数。'
    assert query('air','改成9月。',h)==query('air','2015年9月，万柳西北风的有效读数。')
    assert query('air','改成10月。',h,'换成9月。')==query('air','2015年10月，万柳西北风的有效读数。')
    assert query('air','只换时间，改成2016年上半年。',h)==query('air','2016年上半年，万柳西北风的有效读数。')


@pytest.mark.parametrize('domain,text', [
    ('service','2024年1月，网站和电话的工单量。'),
    ('service','2024年1月，网站和电话，按行政区对比办结率。'),
    ('service','2024年1月，网站和皇后区，按行政区对比工单量。'),
    ('air','2014年和2016年，按年份统计有效读数。'),
    ('air','2014年和2015年3月，统计有效读数。'),
    ('air','2016年对比2015年的有效读数。'),
    ('air','2016年，按风向看有效读数和观测记录数，取最低的三个。'),
    ('air','2016年，按月份看有效读数，哪五个监测站的有效读数最多？'),
    ('air','2016年，按风向每组取有效读数最多的前五名。'),
    ('factory','2023年，一线和二线的产量。'),
    ('factory','2023年，按生产线统计产量，取最低的三万元。'),
    ('inspections','全年，给我看检查人员姓名。'),
])
def test_ambiguous_or_unknown_qualifiers_stay_blocked(domain,text):
    with pytest.raises(api.MetricPlanError):
        query(domain,text)


@pytest.mark.parametrize('change', [
    '只保留东风那个筛选。','只保留工单状态。','只保留那个条件。','只改时间，改成南风。',
    '只改日期，改成2016年2月并换成西风。','改成0月。','保留日期，时间限制去掉。',
    '日期和小时保留。','只保留监测站筛选，排除万柳。','只保留西北风筛选，取消风向限制。',
])
def test_invalid_follow_up_never_silently_broadens(change):
    with pytest.raises(api.MetricPlanError):
        query('air',change,'2015年6月万柳西北风有效读数。')


@pytest.mark.parametrize('alias',['工作日类型','是否工作日','工作日标识'])
def test_grouping_label_cannot_inject_its_embedded_enum(alias):
    basic = query('mobility','2011年2月的租车次数。')
    grouped = {**basic,'dimensions':['calendar']}
    assert query('mobility',f'2011年2月，按{alias}查租车次数。')==grouped
    assert query('mobility',f'2011年2月，按{alias}，哪两个{alias}的租车次数最多？')=={
        **grouped,'order':['rides',True],'top':2}
    assert query('mobility',f'2011年2月，非工作日，按{alias}统计租车次数。')=={
        **grouped,'filters':{'calendar':['eq','0']}}
    assert query('mobility',f'2011年2月，只看工作日，按{alias}统计租车次数。')=={
        **grouped,'filters':{'calendar':['eq','1']}}


def test_repair_restates_shared_columns_and_never_mutates_proposal():
    from apps.db import fact_metrics as facts
    cat = json.loads((Path(__file__).resolve().parents[1]/'backend/business_profiles/service-v1.json').read_bytes())['metric_catalog']
    scope = query('service','2024年1月按行政区统计工单量和办结量。')
    wrong = {'metrics':['tickets','rate'],'dimensions':['borough']}
    with pytest.raises(api.MetricPlanError) as rejected:
        facts.plan(wrong,cat,scope)
    message = str(rejected.value)
    assert 'tickets' not in message and 'finished' in message and 'rate' in message
    assert str(['工单量','办结量']) in message
    assert wrong['metrics']==['tickets','rate']
    assert facts.plan({**wrong,'metrics':['tickets','finished']},cat,scope)['metrics']==scope['metrics']
