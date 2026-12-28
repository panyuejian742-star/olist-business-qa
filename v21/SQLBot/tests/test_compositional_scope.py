"""Contracts for composition. Use deliberately noisy plans and independent data."""
import json

import pytest

from test_metric_query import CAT, db, filtered_db, filtered_execute, m


def plan(q, history=(), metrics=('orders',), dims=()):
    scope = m.resolve_scope(q, history, CAT)
    raw = json.dumps(dict(metrics=metrics, dimensions=dims))
    selected = m.parse_plan(raw, CAT, scope)
    return scope, selected, m.compile_plan(selected, scope, CAT)['sql']


@pytest.mark.parametrize('basis', ['收货月', '实际到货月', '送达月份', '实际收货时间', '签收月'])
@pytest.mark.parametrize('shift,expected', [('上个月', '2017-12'), ('下个月', '2018-02'), ('去年同期', '2017-01')])
def test_date_axis_survives_two_independent_edits(basis, shift, expected):
    hist = [f'按{basis}计算，2018年1月PA州有多少单已送达？', '地区改为SC州，还是看订单数量。']
    scope, p, sql = plan(f'保持地区，{shift}的支付客单价？', hist, ('aov',))
    assert scope['state'] == 'SC' and scope['period'][0] == expected
    assert scope['date_basis'] == 'delivery'
    assert 'delivery_month' in sql and 'order_month' not in sql and not p['dimensions']


@pytest.mark.parametrize('basis', ['下单月', '收货月'])
def test_change_clock_without_inventing_distribution(basis):
    old = '实际收货月' if basis == '下单月' else '下单月'
    hist = [f'按{old}计算，2017年11月SP州支付客单价是多少？']
    scope, p, _ = plan(f'只改为按{basis}统计，其余不变。', hist)
    assert scope['date_basis'] == ('delivery' if basis == '收货月' else 'purchase')
    assert p['metrics'] == ['aov'] and p['dimensions'] == []


@pytest.mark.parametrize('column', ['商品销量', '售出件数', '商品件数'])
@pytest.mark.parametrize('direction,desc', [('从小到大', False), ('从多到少', True)])
def test_rank_by_second_measure_with_extra_model_field(column, direction, desc):
    adjective = '最多' if desc else '最少'
    q = f'2017年已送达订单，{column}{adjective}的三个客户州，按件数{direction}，列出客户州、商品成交额和{column}。'
    scope, p, sql = plan(q, metrics=('items','orders','gmv'), dims=('category',))
    assert p['dimensions'] == ['state'] and p['metrics'] == ['gmv','items']
    assert p['sort_by'] == 'items' and scope['ordering']['descending'] == desc
    assert 'LIMIT 3' in sql


def test_omitted_subject_in_range_uses_same_field(filtered_db):
    rows, _, scope = filtered_execute(filtered_db, '2017年1月，订单支付总额高于85又低于150的已送达订单，商品成交额是多少？')
    assert [f['op'] for f in scope['filters'] if f['field']=='order_payment_total'] == ['gt','lt']
    assert rows == filtered_db.execute("SELECT SUM(order_goods_total_brl) FROM business.order_metrics WHERE delivered_flag=1 AND order_month='2017-01' AND order_payment_total_brl>85 AND order_payment_total_brl<150").fetchall()


@pytest.mark.parametrize('label', ['还是原来的品类', '该品类', '这个品类'])
def test_category_is_a_predicate_but_old_axis_is_not(label):
    history=['2017年上半年客户州为SC，按月查看 beleza_saude 品类的商品成交额。']
    scope,p,sql=plan(f'{label}，不再按月，汇总售出件数和商品成交额。',history)
    assert p['metrics']==['items','gmv'] and p['dimensions']==[]
    assert 'beleza_saude' in sql and scope['state']=='SC'


def test_record_bound_can_be_cleared_without_releasing_payment_method():
    history = ['2017年8月已送达，借记卡单笔支付金额不少于45的支付笔数有多少？', '那下个月呢？']
    s,p,sql=plan('不限支付金额了，其他条件不变，支付笔数和金额合计呢？',history)
    assert s['period'][0]=='2017-09' and p['metrics']==['payment_records','payments']
    assert 'debit_card' in sql and '45' not in sql


@pytest.mark.parametrize('q', [
    '按下单月和收货月拆开，订单量？', '按付款月统计付款总额', '按预估到货月统计订单数',
    '按签收月升序，列下单月份、支付客单价', '未实际收货的订单按预计收货月统计。',
    '商品成交额最低的三个州，按成交额降序', '支付金额最少的客户州',
    '按支付方式统计支付金额，列出支付方式、支付金额和未知指标。',
    '整单支付总额低于45又超过90的已送达订单数', '未定义品类和商品成交额按客户州降序',
])
def test_conflicting_or_partial_plans_cannot_execute(q):
    with pytest.raises(m.MetricPlanError):
        plan('2017年上半年，'+q)


def test_measure_axis_and_sort_key_are_distinct():
    q='2018年上半年按实际到货月分组，按去重成交买家人数降序取前2名，返回月份、支付总额和去重成交买家人数。'
    s,p,sql=plan(q)
    assert (p['metrics'],p['dimensions'],p['sort_by'])==(['payments','buyers'],['month'],'buyers')
    assert s['date_basis']=='delivery' and 'LIMIT 2' in sql


@pytest.mark.parametrize('axis,columns', [
    ('客户州', ['state']), ('下单月份', ['month']), ('客户州和下单月份', ['state','month'])
])
def test_reuse_grouping_is_opt_in_and_independent_of_limits(axis, columns):
    history = [f'2017年上半年按{axis}分组，汇总商品成交额。']
    scope,p,_ = plan('沿用上次的分组，改查支付客单价。',history)
    assert p['dimensions']==columns and p['metrics']==['aov'] and p['top'] is None
    _,p,_=plan('沿用原分组，改为统计去重成交买家人数。',history+['分组不变，改查支付总额。'])
    assert p['dimensions']==columns and p['metrics']==['buyers']
    _,p,_=plan('时间范围不变，只返回支付客单价。',history)
    assert p['dimensions']==[]


@pytest.mark.parametrize('old', ['2018年3月订单数', '2018年按卖家州分组看订单数', '2017年各州的退款金额'])
def test_cannot_invent_or_reuse_rejected_group(old):
    with pytest.raises(m.MetricPlanError):
        plan('保持分组不变，查看商品成交额。',[old])


def test_fresh_topic_discards_old_scope_and_output():
    old=['2017年8月按实际收货月计算，RJ州的商品成交额。','另一个问题：2018年1月全国下单的支付总额？']
    s,p,_=plan('那上个月呢？',old)
    assert s['date_basis']=='purchase' and s['state'] is None and p['metrics']==['payments']
    s,_,sql=plan('重新开始，2017年上半年商品成交额？',old[:1],('gmv',))
    assert s['state'] is None and 'order_month' in sql


@pytest.mark.parametrize('group', ['商品品类', '支付方式'])
def test_reset_or_ambiguous_dimension_reference(group):
    history=[f'2017年按{group}分组，汇总金额。']
    with pytest.raises(m.MetricPlanError):
        plan(f'只看这个{group}的支付总额。',history)


def test_payment_population_survives_new_record_threshold():
    history=['2017年第一季度已送达订单按支付方式看支付金额。']
    s,p,sql=plan('只看单笔支付金额高于77的记录，按支付方式列出支付笔数和金额合计。',history)
    assert 'payment_record_value_brl > 77' in sql and p['metrics']==['payment_records','payments']
    assert p['dimensions']==['payment_type'] and s['period']==['2017-01','2017-04']


def test_recipient_deadline_definition_does_not_select_a_different_date():
    s,p,sql=plan('2017年10月实际到货的准时交付率，承诺到货日当天收货算按时。',metrics=('on_time_rate',))
    assert 'delivery_month' in sql and 'on_time_flag' in sql
    with pytest.raises(m.MetricPlanError):
        plan('2017年10月按预计送达日期看准时交付率。')


def test_two_aggregates_do_not_multiply_buyers_by_line_count():
    s,p,sql=plan('2018年2月，已送达订单的商品销量和去重成交买家人数。')
    assert p['metrics']==['items','buyers']
    assert 'delivered_item_count' in sql and 'COUNT(DISTINCT' in sql and 'JOIN' not in sql


@pytest.mark.parametrize('axis',['下单月','实际收货月'])
def test_single_calendar_month_marker_is_not_implicit_output(axis):
    question = f'2017年5月已送达订单数，按{axis}统计。'
    s,p,sql = plan(question,metrics=('delivered_orders',))
    assert not p['dimensions'] and 'GROUP BY' not in sql
    s,p,sql = plan(f'2017年5月按{axis}分组，返回月份和已送达订单数。')
    assert p['dimensions']==['month'] and 'GROUP BY' in sql
