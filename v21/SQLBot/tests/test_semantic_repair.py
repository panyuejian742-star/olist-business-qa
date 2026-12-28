"""Semantic contracts for time edits, amount subjects and typed plan recovery."""
import json

import pytest

from test_metric_query import CAT, db, filtered_db, filtered_execute, m, mixed_payment_db


@pytest.mark.parametrize('change',['改看', '改查', '换成', '改为'])
@pytest.mark.parametrize('month',[1,7,12])
def test_same_year_in_a_compound_edit(change, month):
    history=['2018年2月SC州，整单支付总额高于87 BRL的已送达订单数是多少？']
    text=f'{change}同年{month}月，客户州和支付条件都不变，返回去重成交买家人数。'
    scope=m.resolve_scope(text,history,CAT)
    assert scope['period'][0]==f'2018-{month:02}' and scope['state']=='SC'
    assert any(f['field']=='order_payment_total' and f['value']=='87' for f in scope['filters'])
    p=m.parse_plan('{"metrics":["orders"],"dimensions":[]}',CAT,scope)
    assert p['metrics']==['buyers']
    next_scope=m.resolve_scope('那下个月呢？',history+[text],CAT)
    assert next_scope['period'][0]==scope['period'][1] and next_scope['state']=='SC'


@pytest.mark.parametrize('suffix',['同年3月和4月','同年3月12日','同年13月','同年0月','同年2月到同年4月','同年5月底','同年3月和上月'])
def test_never_silently_truncate_time_changes(suffix):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('改查'+suffix+'，订单数。',['2018年1月订单数'],CAT)


@pytest.mark.parametrize('axis', ['实际到货月','收货月份','实际送达月'])
def test_basis_only_is_not_an_old_group(db,axis):
    old=[f'2017年1月按{axis}统计，SP州商品成交额。']
    rows,sql,scope=filtered_execute(db,'只改为按下单月统计，其余不变。','aov',old)
    assert 'order_month' in sql and 'GROUP BY' not in sql
    assert scope['state']=='SP' and scope['metric_hint']=='gmv'
    assert rows==db.execute("select sum(order_goods_total_brl) from business.order_metrics where order_month='2017-01' and customer_state='SP' and delivered_flag=1").fetchall()


@pytest.mark.parametrize('cue',['现在改查','现在换成','当前改为','接下来改看'])
def test_discourse_marker_is_not_a_request_for_live_data(cue):
    q=cue+'按实际到货月分组，按月份升序，返回月份、支付总额。'
    assert not m.policy_refusal(q,CAT)
    s=m.resolve_scope(q,['2018年第二季度RJ州已送达订单的支付总额。'],CAT)
    assert s['date_basis']=='delivery' and s['period']==['2018-04','2018-07'] and s['state']=='RJ'


@pytest.mark.parametrize('text',['当前全国订单总数','现在的支付金额','现在改看实时销售数据','现在改看今天的订单量'])
def test_live_queries_still_stop(text):
    assert m.policy_refusal(text,CAT)


@pytest.mark.parametrize('verb',['算作','也算','视为'])
def test_due_date_definition_only(verb):
    q=f'2018年4月按下单时间查准时送达率。以承诺到货日期当天收货{verb}准时。'
    assert m.resolve_scope(q,[],CAT)['date_basis']=='purchase'
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('以承诺到货日期统计，准时交付率。',[],CAT)


@pytest.mark.parametrize('unit',['位','名','个'])
def test_qualified_buyer_count_in_parallel_output(unit):
    q=f'2017年1月已送达，订单支付总额高于40且低于210的订单有多少单、多少{unit}去重成交买家？'
    s=m.resolve_scope(q,[],CAT)
    assert s['metric_hints'][-1]=='buyers' and s['metric_hints'][0] in ('delivered_orders','orders')
    assert {f['op'] for f in s['filters'] if f['field']=='order_payment_total'}=={'gt','lt'}


@pytest.mark.parametrize('method',['信用卡','代金券','银行票据'])
@pytest.mark.parametrize('cue',['只想知道','仅返回','只要'])
def test_output_focus_cannot_restrict_the_payment_set(mixed_payment_db,method,cue):
    q=f'2017年1月SP州已送达订单中，哪些使用过{method}？{cue}这批订单的整单支付总额。其他付款方式也计入。'
    rows,sql,_=filtered_execute(mixed_payment_db,q)
    expected=filtered_execute(mixed_payment_db,f'2017年1月SP州已送达订单中，使用过{method}的整单支付总额，包括其他付款方式。')[0]
    assert rows==expected and 'EXISTS' in sql and 'JOIN' not in sql


@pytest.mark.parametrize('cue',['仅使用','只用','没有用过','排除','仅含','只计入'])
def test_method_exclusivity_or_negation_is_not_membership(cue):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(f'2018年1月已送达订单，{cue}信用卡。只返回整单支付总额，其他方式也计入。',[],CAT)


def order_scope():
    return m.resolve_scope('2018年上半年按客户州分组，按商品成交额降序取前4名，列客户州、商品成交额。',[],CAT)


@pytest.mark.parametrize('value',[['gmv'],'gmv DESC','gmv desc'])
def test_normalize_only_unambiguous_redundant_sort_markup(value):
    bad=json.dumps(dict(metrics=['gmv'],dimensions=['state'],top=4,sort_by=value))
    with pytest.raises(m.MetricPlanError):
        m.parse_plan(bad,CAT)
    s=order_scope()
    p=m.parse_plan(bad,CAT,s)
    assert p['sort_by']=='gmv' and p['top']==4
    assert 'ORDER BY gmv DESC' in m.compile_plan(p,s,CAT)['sql']


@pytest.mark.parametrize('value',[['gmv','items'], [], ['buyers'], ['gmv desc'], 'gmv ASC','gmv DESC NULLS FIRST', 'orders DESC', 'x desc',True,{}])
def test_untrusted_sort_shapes_still_rejected(value):
    with pytest.raises(m.MetricPlanError):
        m.parse_plan(json.dumps(dict(metrics=['gmv'],dimensions=['state'],top=4,sort_by=value)),CAT,order_scope())


def test_scalar_containers_and_integral_limit_match_verified_slots_only():
    s=order_scope()
    raw=dict(metrics='gmv',dimensions='state',top='4',sort_by='gmv')
    assert m.parse_plan(json.dumps(raw),CAT,s)==dict(metrics=['gmv'],dimensions=['state'],top=4,sort_by='gmv',unsupported=None)
    for patch in [dict(metrics='items'),dict(dimensions='month'),dict(top='5'),dict(top='04'),dict(top=True),dict(extra='foo')]:
        with pytest.raises(m.MetricPlanError):
            m.parse_plan(json.dumps({**raw,**patch}),CAT,s)


@pytest.mark.parametrize('cue',['筛选条件不变，','客户州和支付条件都不变，','沿用之前的条件，'])
def test_month_replacement_may_follow_scope_clause(cue):
    history=['2018年1月BA州，已送达订单且订单支付总额大于60 BRL的商品成交额。']
    edit=cue+'改看同年7月的商品成交额。'
    s=m.resolve_scope(edit,history,CAT)
    assert s['period']==['2018-07','2018-08'] and s['state']=='BA' and s['metric_hint']=='gmv'
    assert any(f['field']=='order_payment_total' and f['value']=='60' for f in s['filters'])
    assert m.resolve_scope('那上个月呢？',history+[edit],CAT)['period'][0]=='2018-06'


@pytest.mark.parametrize('history', [[],['2018年第二季度客户州为MG的订单数'],['2017年12月到2018年2月订单数']])
def test_scope_clause_cannot_create_a_year_anchor(history):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('条件不变，改查同年7月商品成交额。',history,CAT)


@pytest.mark.parametrize('earlier',['2018年4月按州列出支付总额','2018年4月SP州支付总额'])
def test_metric_alone_does_not_create_a_payment_predicate(earlier):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('改看同年5月，客户州和支付条件都不变，商品成交额。',[earlier],CAT)


@pytest.mark.parametrize('suffix',['不过不计入其他支付方式','其他支付方式也要计入，但只含代金券','不包括别的付款方式'])
def test_conflicting_payment_scope_stays_ambiguous(suffix):
    q='2017年10月，已送达订单中使用过代金券的有哪些？只返回整单支付总额。'+suffix
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(q,[],CAT)


def test_duplicate_plan_keys_do_not_authorize_implicit_repair():
    raw='{"metrics":["gmv"],"dimensions":["state"],"sort_by":"buyers","sort_by":["gmv"],"top":4}'
    with pytest.raises(m.MetricPlanError):
        m.parse_plan(raw,CAT,order_scope())
