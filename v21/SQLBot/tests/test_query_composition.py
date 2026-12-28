"""Composition tests execute the compiler output on small deliberately non-uniform facts."""
import json

import pytest
import sqlglot

from test_metric_query import CAT, db, filtered_db, mixed_payment_db, m


def ask(db, question, history=(), fallback='gmv'):
    refusal=m.policy_refusal(question,CAT)
    assert not refusal,refusal
    scope=m.resolve_scope(question,list(history),CAT)
    raw=json.dumps(dict(metrics=[fallback],dimensions=[]))
    plan=m.parse_plan(raw,CAT,scope)
    result=m.compile_plan(plan,scope,CAT)
    sql=sqlglot.transpile(result['sql'],read='postgres',write='sqlite')[0]
    cursor=db.execute(sql)
    return cursor.fetchall(),[c[0] for c in cursor.description],result


@pytest.mark.parametrize('action',['改为','改查','换到'])
@pytest.mark.parametrize('prefix',['其余条件保持不变','其他筛选保持不变','原有条件不变'])
def test_change_month_after_an_edit_clause(filtered_db,action,prefix):
    history=['2016年3月RJ州的商品成交额。','另一个问题，2017年4月已送达订单中，订单支付总额超过85 BRL的订单数。']
    rows,cols,out=ask(filtered_db, f'{prefix}，{action}同年1月，查询订单数。',history)
    assert rows==[(1,)] and cols==['orders']
    assert 'RJ' not in out['sql'] and 'order_payment_total_brl > 85' in out['sql']


def test_month_and_payment_references_resolve_separately(filtered_db):
    q='同一付款方式在这个月的支付记录金额合计是多少？'
    row,_,_=ask(filtered_db,q,['2017年1月已送达订单中，信用卡支付记录有多少笔？'])
    assert row==[(120,)]
    with pytest.raises(m.MetricPlanError,match='支付方式|付款方式'):
        m.resolve_scope(q,['2017年1月已送达订单中，按付款方式统计支付记录笔数。'],CAT)
    for h in [[],['2017年上半年信用卡支付总额。']]:
        with pytest.raises(m.MetricPlanError):
            m.resolve_scope(q,h,CAT)


@pytest.mark.parametrize('method,expected',[('信用卡',205),('银行票据',275),('代金券',70)])
@pytest.mark.parametrize('scope',['这些订单的其他付款方式','同一订单其余支付方式','该订单内的全部支付方式'])
def test_include_other_tenders_once_per_order(mixed_payment_db,method,expected,scope):
    # O6 has two payments (60 + 25) and the shared fixture leaves its total NULL.
    mixed_payment_db.execute("UPDATE business.order_metrics SET order_payment_total_brl=85 WHERE order_id='O6'")
    q=f'2017年1月已送达订单里，使用过{method}的订单的整单支付总额是多少？需要计入{scope}的付款。'
    rows,_,out=ask(mixed_payment_db,q)
    assert rows==[(expected,)] and 'EXISTS' in out['sql']


@pytest.mark.parametrize('tail',['不应计入同一订单其他支付方式','不要计入同一订单的所有付款方式',
                                 '排除其他支付方式','只纳入信用卡付款部分'])
def test_no_whole_order_sum_on_exclusive_or_negated_scope(tail):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年1月已送达，使用过信用卡的订单的整单支付总额。'+tail,[],CAT)


@pytest.mark.parametrize('cue',['延误订单数','延迟单量','逾期订单数','晚到单量'])
def test_late_is_a_count_of_known_late_flags(filtered_db,cue):
    filtered_db.execute("UPDATE business.order_metrics SET on_time_flag=NULL WHERE customer_state='RJ'")
    q=f'2017年1月下单的已送达订单中，{cue}是多少？'
    rows,cols,_=ask(filtered_db,q)
    assert rows==[(1,)] and cols==['late_orders']
    rows,_,_=ask(filtered_db,f'按实际送达月统计2017年3月的{cue}。')
    assert rows==[(0,)]


@pytest.mark.parametrize('receipt',['实际收货日期','实际送达日','实际到货日期'])
def test_comparison_does_not_replace_the_purchase_clock(filtered_db,receipt):
    q=f'2017年1月下单并已送达的订单中，有多少单{receipt}晚于预计送达日？'
    rows,_,out=ask(filtered_db,q)
    assert rows==[(1,)] and 'order_month' in out['sql'] and 'delivery_month' not in out['sql']


def test_late_rank_on_delivery_clock(filtered_db):
    q='2017年一季度实际送达的订单，实际到货日期晚于预计送达日期算延误。按延误单量从多到少取前1名，列出客户州、延误订单数。'
    rows,cols,out=ask(filtered_db,q)
    assert rows==[('SP',1)] and cols==['state','late_orders'] and 'delivery_month' in out['sql']


@pytest.mark.parametrize('bad',['按预计送达日期统计延误订单数','统计延误超过3天的订单数','未延误单量',
                               '统计商品成交额，要求实际到货日晚于预计送达日','不晚于预计送达日期的订单量'])
def test_unsupported_deadline_predicates_do_not_disappear(bad):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年1月'+bad,[],CAT)


def test_count_cancelled_includes_all_statuses_in_total(filtered_db):
    q='2017年1月总共下了几单，其中多少单已取消？下单总数包括所有状态。'
    rows,cols,out=ask(filtered_db,q)
    assert rows==[(3,1)] and cols==['orders','cancelled_orders']
    assert 'AVG' not in out['sql'] and "order_status =" not in out['sql']


def test_ranked_cancelled_is_not_a_where_clause(filtered_db):
    q='2017年1月按全部状态订单量排前两个客户州，按订单量降序，返回客户州、订单量、其中已取消的订单数。'
    rows,cols,_=ask(filtered_db,q)
    assert rows==[('SP',2,0),('RJ',1,1)] and cols==['state','orders','cancelled_orders']


@pytest.mark.parametrize('digits,unit',[('一',1),('两',2),('3',3),('四',4)])
@pytest.mark.parametrize('metric,field', [('支付客单价','aov'),('准时交付率','on_time_rate')])
def test_round_only_the_final_aggregate(filtered_db,digits,unit,metric,field):
    filtered_db.execute("UPDATE business.order_metrics SET order_payment_total_brl=13.5782 WHERE rowid=1")
    filtered_db.execute("UPDATE business.order_metrics SET on_time_flag=1 WHERE rowid=4")
    rows,cols,_=ask(filtered_db,f'2017年全国的{metric}是多少？四舍五入保留{digits}位小数。',fallback=field)
    expected=round((13.5782+70+50)/3 if field=='aov' else 100*2/3,unit)
    assert rows==[(expected,)] and cols==[field]


@pytest.mark.parametrize('bad',['四舍五入到9位小数','不要四舍五入到两位小数','保留两位小数，也保留一位小数','截断到两位小数'])
def test_conflicting_rounding_does_not_execute(bad):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年订单取消率，'+bad,[],CAT)


@pytest.mark.parametrize('limit,expected',[(30,(1,5)),(60,(2,55)),(80,(3,125))])
def test_select_orders_then_filter_payment_facts(mixed_payment_db,limit,expected):
    first='2017年1月已送达订单里，整单支付总额高于90 BRL的有多少单？'
    q=f'只看这批订单中单笔金额低于{limit} BRL的支付记录。这样的记录有多少笔，金额合计多少？'
    rows,cols,out=ask(mixed_payment_db,q,[first])
    assert rows==[expected] and cols==['payment_records','payments']
    assert 'EXISTS' in out['sql'] and 'order_id' in out['sql'] and 'JOIN' not in out['sql']


@pytest.mark.parametrize('wrong',['2017年1月已送达订单数。','2017年1月各客户州，整单支付总额超过60的已送达订单数。'])
def test_cannot_invent_prior_order_subset(wrong):
    q='只统计这些订单里单笔金额不足20 BRL的支付记录，笔数和金额合计。'
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(q,[wrong],CAT)


@pytest.fixture
def scoped_db(mixed_payment_db):
    cx=mixed_payment_db
    cx.execute('ALTER TABLE business.order_metrics ADD COLUMN payment_records INTEGER')
    cx.execute('UPDATE business.order_metrics SET payment_records=(SELECT count(*) FROM business.delivered_payments p WHERE p.order_id=order_metrics.order_id)')
    return cx


@pytest.mark.parametrize('n,count,units',[(2,2,3),(3,1,2),(4,0,0)])
def test_filter_by_all_payment_rows_not_just_method_rows(scoped_db,n,count,units):
    a='2017年1月下单且已送达的订单中，有多少单使用过银行票据？'
    b=f'只保留至少有{n}条支付记录的订单，还有几单？'
    rows,_,_=ask(scoped_db,b,[a])
    # O6 is also a matching two-record order, but has no item facts.
    assert rows==[(count+(n==2),)]
    rows,_,out=ask(scoped_db,'这批订单一共卖出了多少件商品？包括订单内所有商品。',[a,b])
    assert rows==[(units,)] and 'EXISTS' in out['sql']


@pytest.mark.parametrize('method,expect',[('代金券',2),('信用卡',1),('银行票据',0)])
def test_anti_membership_covers_every_tender_of_an_order(scoped_db,method,expect):
    q=f'2017年1月已送达订单里，有几单完全没有使用{method}且实际支付记录至少两笔？只统计订单数。'
    rows,_,out=ask(scoped_db,q)
    assert rows==[(expect,)] and 'NOT EXISTS' in out['sql']


@pytest.mark.parametrize('metric,question,key',[
    ('payments','2017年1月全国的支付总额。','order_payment_total_brl'),
    ('payments','2017年1月已送达订单的信用卡支付记录金额合计。','payment_amount_brl'),
    ('payment_records','2017年1月已送达订单的信用卡支付记录笔数。','payment_records'),
    ('multipay_orders','2017年1月有多少已送达订单有多笔支付记录？','multi_payment_orders')])
def test_interoperable_export_never_changes_result_values(filtered_db,metric,question,key):
    rows,cols,answer=ask(filtered_db,question,fallback=metric)
    assert cols==[metric]
    exported=m.export_metric_result(answer,cols,rows)
    assert exported=={'columns':[key],'rows':rows}
    with pytest.raises(m.MetricPlanError):
        m.export_metric_result(answer,['unknown'],rows)
    with pytest.raises(m.MetricPlanError):
        m.export_metric_result(answer,cols,[['wrong','width']])


@pytest.mark.parametrize('bad', [
    '2017年1月晚到单量，当天送到算延误。',
    '2017年1月按全部状态的订单数，其中多少单被取消？只算已送达订单。',
    '2017年1月已送达的订单，完全未用信用卡且实际支付记录至少2.5笔，订单数。',
    '2017年1月已送达的订单，使用信用卡且实际支付记录至少3笔，统计支付记录笔数。',
])
def test_conflicting_grains_and_dates_do_not_compile(bad):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(bad,[],CAT)


@pytest.mark.parametrize('change', ['改到次月，','所有状态，','取消州筛选，','改为RJ州，'])
def test_cross_fact_reference_cannot_change_population(change):
    history=['2017年1月SP州已送达订单里，整单支付总额高于200的有多少单？']
    question=change+'只看这些订单中单笔金额低于40的支付记录，笔数和金额合计。'
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(question,history,CAT)


def test_rounding_cannot_flip_ranking_into_a_tie(filtered_db):
    filtered_db.execute("UPDATE business.order_metrics SET order_payment_total_brl=13.571 WHERE customer_state='RJ'")
    filtered_db.execute("UPDATE business.order_metrics SET order_payment_total_brl=13.573 WHERE customer_state='SP'")
    rows,cols,_=ask(filtered_db,'2017年按支付客单价降序取前1名，列出客户州、支付客单价。保留两位小数。',fallback='aov')
    assert cols==['state','aov'] and rows==[('SP',13.57)]


def test_model_cannot_add_a_conditional_count():
    scope=m.resolve_scope('2017年经营情况',[],CAT)
    with pytest.raises(m.MetricPlanError):
        m.compile_plan(m.parse_plan('{"metrics":["late_orders"],"dimensions":[]}',CAT,scope),scope,CAT)


@pytest.mark.parametrize('payload',[True, -1, 7, '1'])
def test_compiler_validates_precision_even_after_planning(payload):
    scope=m.resolve_scope('2017年支付客单价是多少？',[],CAT)
    plan=m.parse_plan('{"metrics":["aov"],"dimensions":[]}',CAT,scope)
    with pytest.raises(m.MetricPlanError):
        m.compile_plan(plan,dict(scope,precision=payload),CAT)


@pytest.mark.parametrize('dimension',['品类','商品品类','商品明细','商品类别'])
@pytest.mark.parametrize('amount',['支付金额','实付金额','客户付款的金额','订单支付总额'])
def test_no_fabricated_item_payment_allocation(dimension,amount):
    q=f'请把{amount}按{dimension}分配，计算各组金额。'
    with pytest.raises(m.MetricPlanError,match='分摊'):
        m.resolve_scope(q,[],CAT)


def test_unallocatable_payment_is_not_item_gmv(filtered_db):
    rows,fields,_=ask(filtered_db,'2017年1月已送达订单里，整单支付总额超过90 BRL的商品成交额。')
    assert fields==['gmv'] and rows==[(100,)]


@pytest.mark.parametrize('term',['同一种付款方式','同一个支付方式','该支付方式'])
def test_grouped_payment_is_not_one_payment(term):
    with pytest.raises(m.MetricPlanError,match='单个支付方式'):
        m.resolve_scope(f'{term}在这个月的支付记录笔数。',['2017年1月已送达订单按付款方式统计支付记录金额合计。'],CAT)


@pytest.mark.parametrize('tail',['的有几单','的订单数','，还有几单'])
def test_minimum_before_count(scoped_db,tail):
    rows,_,out=ask(scoped_db,'2017年1月已送达订单里完全没有使用代金券且实际支付记录至少两笔'+tail+'？')
    assert rows==[(2,)] and 'NOT EXISTS' in out['sql']


@pytest.mark.parametrize('suffix',['保留两位小数','四舍五入到1位小数'])
def test_projection_precision_is_not_an_extra_column(filtered_db,suffix):
    q=f'2017年各客户州的支付客单价，按支付客单价降序取前一名，列出客户州、支付客单价，{suffix}。'
    rows,cols,_=ask(filtered_db,q)
    assert cols==['state','aov'] and rows==[('SP',95)]


def test_status_is_a_metric_modifier_when_ordering(filtered_db):
    q='2017年按下单月份分组，按所有状态的下单量降序，列出月份、下单量、其中已取消的订单数。'
    rows,cols,_=ask(filtered_db,q)
    assert cols==['month','orders','cancelled_orders'] and rows==[('2017-01',3,1),('2017-02',1,0)]


def test_explicit_single_global_axis_vs_nested_rank(filtered_db):
    q='2017年每个客户州的晚到单量，按晚到单量升序取前1名，返回客户州、晚到单量。'
    rows,cols,_=ask(filtered_db,q)
    assert rows==[('RJ',0)] and cols==['state','late_orders']
    for bad in ['每个州内按商品成交额降序取前二名，列出品类、商品成交额。','每个月按订单数降序取前两个州，列出客户州、订单数。']:
        with pytest.raises(m.MetricPlanError):
            m.resolve_scope('2017年'+bad,[],CAT)


@pytest.mark.parametrize('term',['限定','只限定','仅看'])
def test_tighten_a_method_without_losing_it(filtered_db,term):
    a='2017年1月已送达的订单里，信用卡支付记录笔数。'
    rows,cols,_=ask(filtered_db,term+'单笔金额超过68 BRL，统计支付记录笔数和支付记录金额合计。',[a])
    assert rows==[(1,70)] and cols==['payment_records','payments']


def test_multipayment_gloss_must_match_actual_count(filtered_db):
    q='2017年已送达的订单，按月列出月份、多笔支付订单数，按月份升序。多笔按实际支付记录不少于两笔计算。'
    rows,cols,_=ask(filtered_db,q)
    assert cols==['month','multipay_orders'] and rows==[('2017-01',1),('2017-02',0)]
    for bad in ['三笔','五笔']:
        with pytest.raises(m.MetricPlanError):
            m.resolve_scope(q.replace('两笔',bad),[],CAT)


def test_unavailable_payment_date_precedes_method_conflict():
    with pytest.raises(m.MetricPlanError,match='付款日期'):
        m.resolve_scope('2017年按支付时间统计信用卡与银行票据支付记录笔数。',[],CAT)


@pytest.mark.parametrize('item',['按商品品类','按商品类别','各品类'])
@pytest.mark.parametrize('measure',['客户实付金额','支付记录金额合计','付款总额','实收金额'])
def test_implicit_allocation_never_projects_item_price(item,measure):
    with pytest.raises(m.MetricPlanError,match='分摊'):
        m.resolve_scope(f'2017年已送达订单，{item}统计{measure}。',[],CAT)


@pytest.mark.parametrize('term',['3','三','5'])
def test_filter_threshold_cannot_be_an_installment_count(scoped_db,term):
    q=f'2017年1月已送达订单里，使用过信用卡且实际支付记录至少{term}笔的订单数，按分期数计算。'
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(q,[],CAT)


@pytest.mark.parametrize('code',['beleza_saude','cama_mesa_banho','esporte_lazer'])
@pytest.mark.parametrize('measure,expected',[
    ('商品成交额和商品件数',['gmv','items']),('已售商品件数、商品成交额',['items','gmv'])])
def test_fixed_filter_is_not_an_implicit_output_group(code,measure,expected):
    q=f'2017年第三季度只看{code}品类，查询{measure}。'
    scope=m.resolve_scope(q,[],CAT)
    raw=json.dumps(dict(metrics=expected,dimensions=['category']))
    plan=m.parse_plan(raw,CAT,scope)
    assert plan['dimensions']==[] and plan['metrics']==expected
    sql=m.compile_plan(plan,scope,CAT)['sql']
    assert 'GROUP BY' not in sql and code in sql


@pytest.mark.parametrize('axis,key',[('月份','month'),('客户州','state'),('品类','category')])
def test_named_group_survives_an_item_filter(axis,key):
    q=f'2017年只看beleza_saude品类，按{axis}分组，列出{axis}、商品成交额、商品件数。'
    scope=m.resolve_scope(q,[],CAT)
    plan=m.parse_plan('{"metrics":["items"],"dimensions":[]}',CAT,scope)
    assert plan['dimensions']==[key] and plan['metrics']==['gmv','items']
    assert 'GROUP BY' in m.compile_plan(plan,scope,CAT)['sql']
