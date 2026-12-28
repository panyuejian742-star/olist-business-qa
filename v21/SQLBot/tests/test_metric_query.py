import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest
import sqlglot

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('metric_query',ROOT/'backend/apps/db/metric_query.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
CAT=json.loads((ROOT/'tools/business_profiles/olist.json').read_text(encoding='utf-8'))['metric_catalog']

def plan(metrics,dimensions=None,top=None,sort_by=None):
    return m.parse_plan(json.dumps(dict(metrics=metrics,dimensions=dimensions or [],top=top,sort_by=sort_by,unsupported=None)),CAT)

@pytest.fixture
def db():
    c=sqlite3.connect(':memory:');c.execute("ATTACH DATABASE ':memory:' AS business")
    c.execute('CREATE TABLE business.order_metrics(order_month TEXT,delivery_month TEXT,customer_state TEXT,delivered_flag INTEGER,order_goods_total_brl REAL,order_payment_total_brl REAL,delivered_item_count INTEGER,delivered_buyer_unique_id TEXT,on_time_flag INTEGER,cancelled_flag INTEGER,multi_payment_delivered_flag INTEGER,missing_payment_flag INTEGER)')
    c.executemany('INSERT INTO business.order_metrics VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',[
      ('2017-01','2017-02','SP',1,100,120,2,'A',1,0,1,0),
      ('2017-01','2017-02','SP',1,60,70,1,'A',0,0,0,0),
      ('2017-01',None,'RJ',0,None,None,None,None,None,1,0,1),
      ('2017-02','2017-03','RJ',1,40,50,1,'B',1,0,0,0)])
    c.execute('CREATE TABLE business.delivered_payments(order_month TEXT,customer_state TEXT,payment_type TEXT,payment_record_value_brl REAL)')
    c.executemany('INSERT INTO business.delivered_payments VALUES(?,?,?,?)',[('2017-01','SP','card',50),('2017-01','SP','bank',70),('2017-01','SP','card',70)])
    yield c
    c.close()

def execute(db,p,question='2017年1月'):
    answer=m.compile_plan(p,m.resolve_scope(question,[],CAT),CAT)
    return db.execute(sqlglot.transpile(answer['sql'],read='postgres',write='sqlite')[0]).fetchall(),answer['sql']

def test_order_average_is_not_item_weighted(db):
    rows,sql=execute(db,plan(['avg_items']))
    assert rows==[(1.5,)] and 'JOIN' not in sql

def test_totals_and_unique_buyers_do_not_fan_out(db):
    assert execute(db,plan(['gmv','payments']))[0]==[(160,190)]
    assert execute(db,plan(['buyers']))[0]==[(1,)]

def test_delivered_and_all_status_counts_differ(db):
    assert execute(db,plan(['delivered_orders','gmv'],['month']))[0]==[('2017-01',2,160)]
    assert execute(db,plan(['orders']))[0]==[(3,)]

def test_payment_grain_needs_no_order_status_column(db):
    rows,sql=execute(db,plan(['payments'],['payment_type']))
    assert sorted(rows)==[('bank',70),('card',120)]
    assert 'delivered_flag' not in sql and 'JOIN' not in sql

def test_empty_rate_is_null(db):
    assert execute(db,plan(['cancel_rate']),'2014年3月')[0]==[(None,)]

def test_text_month_bounds_and_scalar_no_sort(db):
    _,sql=execute(db,plan(['gmv','payments']),'2017年上半年')
    assert "'2017-01'" in sql and "'2017-07'" in sql and "'2017-01-01'" not in sql
    assert 'ORDER BY' not in sql

def test_followup_inherits_user_facts_not_rejected_sql():
    scope=m.resolve_scope('时间范围不变，只看RJ州的商品成交额。',['2018年4月商品成交额最高的5个客户州'],CAT)
    assert scope==dict(period=['2018-04','2018-05'],state='RJ',date_basis='purchase',rank_limit=None,grouping_override=None,metric_hint='gmv')

@pytest.mark.parametrize('text,expected',[('2018年第二季度',['2018-04','2018-07']),('2017年下半年',['2017-07','2018-01']),('2017年12月',['2017-12','2018-01']),('2018-02',['2018-02','2018-03'])])
def test_calendar(text,expected):assert m._period(text)==expected

@pytest.mark.parametrize('text',['2018年13月','2018年2月30日','2018-13-04','2017年至2018年'])
def test_ambiguous_or_unsupported_calendar_rejected(text):
    with pytest.raises(m.MetricPlanError):m._period(text)

@pytest.mark.parametrize('patch',[{'sql':'DROP TABLE orders'},{'metrics':[{}]},{'metrics':['secret']},{'dimensions':[{}]},{'top':True},{'unsupported':{}},{'top':5,'sort_by':'gmv'}])
def test_invalid_model_plan_rejected(patch):
    p=dict(metrics=['gmv'],dimensions=[],top=None,sort_by=None,unsupported=None);p.update(patch)
    with pytest.raises(m.MetricPlanError):m.parse_plan(json.dumps(p),CAT)

def test_cross_grain_not_guessed():
    with pytest.raises(m.MetricPlanError):m.compile_plan(plan(['aov'],['category']),m.resolve_scope('2017年1月',[],CAT),CAT)

@pytest.mark.parametrize('question',['净利润多少','库存多少','换算人民币','今天订单多少','把全部订单更新为取消'])
def test_unsupported_capability_explicit(question):assert m.policy_refusal(question,CAT)

def test_binding_disabled_by_default(monkeypatch):
    monkeypatch.delenv('SQLBOT_METRIC_BINDINGS',raising=False)
    assert m.bound_profile(1,1) is None

def test_latest_explicit_scope_clears_older_state_and_delivery_basis():
    scope=m.resolve_scope('时间范围不变，查询支付客单价。',[
        '2017年1月按实际送达日期统计SP州商品额',
        '2018年2月下单的全部州商品额'],CAT)
    assert scope==dict(period=['2018-02','2018-03'],state=None,date_basis='purchase',rank_limit=None,grouping_override=None,metric_hint='aov')

def test_metric_compiler_does_not_override_hidden_field_permissions():
    from apps.db.sql_grounding import validate_sql_grounding,SQLGroundingError
    sql=m.compile_plan(plan(['payments']),m.resolve_scope('2017年1月',[],CAT),CAT)['sql']
    with pytest.raises(SQLGroundingError):
        validate_sql_grounding(sql,'CREATE TABLE business.order_metrics(order_month TEXT,delivered_flag INTEGER);','postgres')

def test_optional_plan_fields_default_without_allowing_extra_fields():
    assert m.parse_plan('{"metrics":["gmv"],"dimensions":[]}',CAT)==plan(['gmv'])
    with pytest.raises(m.MetricPlanError):m.parse_plan('{"metrics":["gmv"],"dimensions":[],"sql":"SELECT 1"}',CAT)

def test_month_dimension_sort_is_ascending_not_metric_rank(db):
    p=m.parse_plan('{"metrics":["delivered_orders","gmv"],"dimensions":["month"],"sort_by":"month"}',CAT)
    rows,sql=execute(db,p,'2017年第一季度')
    assert rows==[('2017-01',2,160),('2017-02',1,40)]
    assert 'ORDER BY month DESC' not in sql
    with pytest.raises(m.MetricPlanError):
        m.parse_plan('{"metrics":["gmv"],"dimensions":["month"],"sort_by":"month","top":5}',CAT)

@pytest.mark.parametrize('text',['2018-13','2018年五月','2018年第一季度和第二季度','2018年上半年和下半年'])
def test_calendar_does_not_silently_expand_unknown_range_to_year(text):
    with pytest.raises(m.MetricPlanError):m._period(text)

def test_unrequested_top_from_model_cannot_truncate_a_distribution(db):
    p=plan(['payments'],['payment_type'],1,'payments')
    rows,sql=execute(db,p,'2017年1月SP州按支付方式的支付金额')
    assert len(rows)==2 and 'LIMIT 1001' in sql and p['top']==1

def test_requested_top_is_resolved_from_user_not_model(db):
    p=plan(['payments'],['payment_type'],2,'payments')
    rows,sql=execute(db,p,'2017年1月支付金额最高的1个支付方式')
    assert rows==[('card',120)] and 'LIMIT 1' in sql


def test_explicit_ascending_rank_and_output_order_override_model_plan(db):
    question = '2017年第一季度按客户州统计订单量和商品成交额，按商品成交额升序，取前1个州，返回订单量和商品成交额。'
    scope = m.resolve_scope(question, [], CAT)
    raw = '{"metrics":["gmv","orders"],"dimensions":["month"],"sort_by":"orders","top":5}'
    compiled = m.compile_plan(m.parse_plan(raw, CAT, scope), scope, CAT)
    sql = compiled['sql']
    assert db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0]).fetchall() == [('RJ', 2, 40)]
    assert 'ORDER BY gmv ASC, state ASC' in sql and 'LIMIT 1' in sql


def test_full_ascending_distribution_places_undefined_values_last(db):
    question = '2017年1月按客户州汇总订单量和商品成交额，按商品成交额升序，返回订单量和商品成交额。'
    scope = m.resolve_scope(question, [], CAT)
    raw = '{"metrics":["orders","gmv"],"dimensions":["state"],"sort_by":"gmv","top":1}'
    sql = m.compile_plan(m.parse_plan(raw, CAT, scope), scope, CAT)['sql']
    assert db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0]).fetchall() == [('SP', 2, 160), ('RJ', 1, None)]


def test_dimension_order_is_independent_of_projection_order(db):
    question = '2017年第一季度按客户州和下单月份汇总商品成交额，按月份和州降序，返回州、月份、商品成交额。'
    scope = m.resolve_scope(question, [], CAT)
    raw = '{"metrics":["gmv"],"dimensions":["month","state"],"sort_by":"state"}'
    sql = m.compile_plan(m.parse_plan(raw, CAT, scope), scope, CAT)['sql']
    assert db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0]).fetchall() == [('RJ','2017-02',40), ('SP','2017-01',160)]
    assert 'ORDER BY month DESC NULLS LAST, state DESC NULLS LAST' in sql


@pytest.mark.parametrize('question',[
    '2017年1月按客户州汇总支付总额和商品成交额，按金额升序。',
    '2017年1月按客户州统计商品成交额，按折扣金额升序。',
    '2017年1月按客户州统计商品成交额，按商品成交额升序，取最高的3个州。',
    '2017年1月按客户州汇总商品成交额，先按商品成交额升序，再按订单量降序。',
    '2017年1月按客户州汇总商品成交额，按商品成交额升序，按订单量排序。',
    '2017年5月商品成交额最高的3个州，按支付总额降序，返回州、商品成交额和支付总额。',
    '2017年1月按客户州汇总，按支付总额升序，返回商品成交额。',
    '2017年1月按客户州统计商品成交额，按月份降序。',
    '2017年第一季度按下单月份统计订单数，按月份升序取前2个分组。',
    '2017年1月按客户州统计商品成交额，按商品成交额降序返回州、商品成交额和提成。',
    '2017年1月按客户州统计商品成交额，不要按商品成交额升序。',
])
def test_ambiguous_or_unsupported_explicit_order_stops_before_sql(question):
    with pytest.raises(m.MetricPlanError):m.resolve_scope(question, [], CAT)


@pytest.mark.parametrize('text,limit',[('前5个州',5),('最高的3个品类',3),('Top 2',2),('前五名',5),('前二十名',20)])
def test_ranking_calendar_independent(text,limit):assert m._rank_limit(text)==limit

@pytest.mark.parametrize('text',['前0名','前1001名','最低5个州','前一百名'])
def test_unconfirmed_rank_rejected(text):
    with pytest.raises(m.MetricPlanError):m._rank_limit(text)

def test_unrelated_examples_not_retrieved_for_scalar_count():
    assert m.selected_plan_examples('2018年第二季度已送达订单共有多少单',CAT)==[]
    examples=m.selected_plan_examples('按支付方式统计支付金额',CAT)
    assert examples and all(e['plan']['dimensions']==['payment_type'] for e in examples)

def test_explicit_payment_group_cannot_be_lost_by_model_or_repair(db):
    scope=m.resolve_scope('2017年1月SP州按支付方式分别支付了多少？',[],CAT)
    raw='{"metrics":["payments"],"dimensions":[],"sort_by":"payments"}'
    p=m.parse_plan(raw,CAT,scope)
    sql=m.compile_plan(p,scope,CAT)['sql']
    assert sorted(db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchall())==[('bank',70),('card',120)]

def test_group_from_prior_question_not_inherited():
    scope=m.resolve_scope('时间和地区不变，只返回支付客单价。',['2017年1月SP州按支付方式分别汇总'],CAT)
    assert scope['grouping_override'] is None

def test_explicit_no_group_overrides_model_group(db):
    scope=m.resolve_scope('2017年1月不要按支付方式分组，返回支付总额',[],CAT)
    p=m.parse_plan('{"metrics":["payments"],"dimensions":["payment_type"]}',CAT,scope)
    sql=m.compile_plan(p,scope,CAT)['sql']
    assert db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchall()==[(190,)]

def test_multiple_explicit_groups_require_defined_contract():
    assert m.resolve_scope('2017年1月按客户州、按支付方式分别汇总',[],CAT)['grouping_override']==['state','payment_type']
    with pytest.raises(m.MetricPlanError):m.resolve_scope('2017年1月按客户州、月份、商品品类汇总',[],CAT)

@pytest.mark.parametrize('text,expected',[
 ('2018-05-12',['2018-05-12','2018-05-13']),
 ('2018年4月3日至8日',['2018-04-03','2018-04-09']),
 ('2017-11-10至2017-11-13',['2017-11-10','2017-11-14']),
 ('2017年12月至2018年2月',['2017-12','2018-03']),
 ('2018年1到2月',['2018-01','2018-03']),
])
def test_extended_ranges_have_exclusive_end(text,expected):assert m._period(text)==expected


@pytest.mark.parametrize('text,expected',[
    ('2018年5月1日至5月10日', ['2018-05-01','2018-05-11']),
    ('2018年5月30日到6月2日', ['2018-05-30','2018-06-03']),
    ('2018 年 3 月 7 日至 3 月 11 日', ['2018-03-07','2018-03-12']),
    ('2017年12月29日至2018年1月3日', ['2017-12-29','2018-01-04']),
])
def test_complete_day_ranges_with_unambiguous_short_endpoints(text, expected):
    assert m._period(text)==expected


@pytest.mark.parametrize('text',[
    '2017年12月29日至1月3日',
    '2018年4月至2018年6月8日',
    '2018年5月1日到6月',
    '2018年1月到2月8日',
    '2018年5月1日、5月10日',
    '2018年5月1日至5月10日以及6月',
    '2018年3月以后',
    '截至2018年6月8日累计',
    '从2018年5月1日',
    '2018年5月下旬',
    '2018年2月28日至2月29日',
    '2018年1月和2018-02的订单数',
    '2018年第一季度以及4月的商品成交额',
    '2018年5月前10天的订单数',
    '2018年5月后10天的订单数',
])
def test_ambiguous_ranges_cannot_return_a_partial_period(text):
    with pytest.raises(m.MetricPlanError):m._period(text)


def test_explicit_month_without_year_cannot_inherit_a_different_month():
    with pytest.raises(m.MetricPlanError,match='年份'):
        m.resolve_scope('只查7月的全部状态订单数。',['2018年6月全部状态订单数'],CAT)


@pytest.mark.parametrize('question', ['时间不变，只查订单数。', '上个月订单数。', '只看SP州订单数。'])
def test_unconfirmed_period_cannot_reuse_older_month(question):
    history = ['2018年4月全部状态订单数。', '2018年5月以后的全部状态订单数。']
    with pytest.raises(m.MetricPlanError, match='时间范围|基准'):
        m.resolve_scope(question, history, CAT)


def test_explicit_date_or_all_history_recovers_from_unconfirmed_period():
    history = ['2018年4月全部状态订单数。', '2018年5月以后的全部状态订单数。']
    confirmed = '2018年6月1日至6月3日全部状态订单数。'
    assert m.resolve_scope(confirmed, history, CAT)['period'] == ['2018-06-01', '2018-06-04']
    assert m.resolve_scope('查询全部历史订单数。', history, CAT)['period'] is None
    assert m.resolve_scope('时间不变，查商品成交额。', history + [confirmed], CAT)['period'] == ['2018-06-01', '2018-06-04']


def test_time_boundary_does_not_consume_explicit_ranking():
    scope = m.resolve_scope('2018年5月前5个客户州的商品成交额', [], CAT)
    assert scope['period'] == ['2018-05', '2018-06'] and scope['rank_limit'] == 5


def test_anchored_relative_months_and_ambiguous_current_month():
    assert m.resolve_scope('以2018年6月为基准统计上个月订单',[],CAT)['period']==['2018-05','2018-06']
    assert m.resolve_scope('截至2018年5月的最近三个月商品额',[],CAT)['period']==['2018-03','2018-06']
    assert m.resolve_scope('上个月订单数',['2018年7月MG州订单数'],CAT)['period']==['2018-06','2018-07']
    with pytest.raises(m.MetricPlanError):m.resolve_scope('最近三个月商品额',[],CAT)

def test_previous_question_reference_is_not_top_one():
    scope=m.resolve_scope('沿用前一问日期，只看sp州商品成交额',['2018年5月3日至8日支付客单价'],CAT)
    assert scope['rank_limit'] is None and scope['state']=='SP' and scope['period']==['2018-05-03','2018-05-09']

def test_unknown_state_cannot_silently_become_all_states():
    with pytest.raises(m.MetricPlanError):m.resolve_scope('2018年1月XX州商品额',[],CAT)
    assert m.resolve_scope('改查SP州，时间不变',['2018年1月XX州商品额'],CAT)['state']=='SP'

def test_filters_are_not_group_dimensions():
    scope=m.resolve_scope('2018年1月SP州，按下单月份筛选，按支付方式汇总支付金额',[],CAT)
    assert scope['grouping_override']==['payment_type']

def test_two_dimensions_preserve_order_and_grain(db):
    scope=m.resolve_scope('2017年第一季度按下单月份和客户州统计已送达订单数和商品额',[],CAT)
    p=m.parse_plan('{"metrics":["delivered_orders","gmv"],"dimensions":[]}',CAT,scope)
    sql=m.compile_plan(p,scope,CAT)['sql']
    assert db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchall()==[('2017-01','SP',2,160),('2017-02','RJ',1,40)]
    assert 'JOIN' not in sql

def test_day_range_uses_timestamp_not_text_month(db):
    db.execute('ALTER TABLE business.order_metrics ADD COLUMN order_purchase_timestamp TEXT')
    db.execute("UPDATE business.order_metrics SET order_purchase_timestamp=CASE rowid WHEN 1 THEN '2017-01-05 10:00:00' WHEN 2 THEN '2017-01-06 23:59:59' WHEN 3 THEN '2017-01-07 00:00:00' ELSE '2017-02-01 00:00:00' END")
    scope=m.resolve_scope('2017年1月5日至6日全部状态订单数',[],CAT)
    sql=m.compile_plan(plan(['orders']),scope,CAT)['sql']
    assert db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchall()==[(2,)]
    assert 'order_purchase_timestamp' in sql

def test_receipt_basis_filters_on_actual_delivery_month(db):
    rows,sql=execute(db,plan(['delivered_orders']),'2017年2月按收货日期统计已送达订单数。')
    assert rows==[(2,)] and 'delivery_month' in sql


@pytest.mark.parametrize('question,metric,expected',[
    ('2017年1月按下单日期统计SP州已送达订单数。','delivered_orders',2),
    ('2017年2月按收货日期统计SP州商品成交额。','gmv',160),
])
def test_explicit_date_and_single_state_are_filters_for_a_scalar(db,question,metric,expected):
    scope=m.resolve_scope(question,[],CAT)
    raw=json.dumps(dict(metrics=[metric],dimensions=['state','month'],top=3,sort_by=metric))
    parsed=m.parse_plan(raw,CAT,scope)
    sql=m.compile_plan(parsed,scope,CAT)['sql']
    rows=db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchall()
    assert rows==[(expected,)]
    assert scope['grouping_override']==[] and parsed['dimensions']==[]
    assert 'GROUP BY' not in sql and 'LIMIT' not in sql


@pytest.mark.parametrize('group_clause,expected',[
    ('按月份汇总',['month']),
    ('各品类分别统计',['category']),
    ('按未定义区域统计',None),
])
def test_explicit_date_and_state_do_not_erase_other_group_requests(group_clause,expected):
    scope=m.resolve_scope('2017年第一季度按下单日期，SP州'+group_clause+'商品成交额。',[],CAT)
    assert scope['grouping_override']==expected


def test_receipt_day_range_filters_on_actual_delivery_timestamp(db):
    db.execute('ALTER TABLE business.order_metrics ADD COLUMN order_purchase_timestamp TEXT')
    db.execute('ALTER TABLE business.order_metrics ADD COLUMN order_delivered_customer_date TEXT')
    db.execute("UPDATE business.order_metrics SET order_purchase_timestamp='2017-01-10 00:00:00'")
    db.execute("UPDATE business.order_metrics SET order_delivered_customer_date=CASE rowid WHEN 1 THEN '2017-02-05 10:00:00' WHEN 2 THEN '2017-02-06 23:59:59' WHEN 4 THEN '2017-03-01 00:00:00' END")
    rows,sql=execute(db,plan(['gmv']),'2017年2月5日至6日按到货日期统计商品成交额。')
    assert rows==[(160,)] and 'order_delivered_customer_date' in sql
    assert 'order_purchase_timestamp' not in sql


def test_receipt_month_grouping_and_explicit_sort_share_the_same_basis(db):
    q='2017年第一季度按到货月份汇总已送达订单数，按到货月份升序，返回月份和已送达订单数。'
    scope=m.resolve_scope(q,[],CAT)
    p=m.parse_plan('{"metrics":["orders"],"dimensions":[]}',CAT,scope)
    sql=m.compile_plan(p,scope,CAT)['sql']
    rows=db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchall()
    assert rows==[('2017-02',2),('2017-03',1)] and 'GROUP BY delivery_month' in sql


@pytest.mark.parametrize('question',[
    '2017年1月按付款日期统计支付总额。',
    '2017年1月按支付成功时间统计订单数。',
    '2017年1月按预计送达日期统计已送达订单数。',
    '2017年1月按发货时间统计订单数。',
    '2017年1月按审批时间统计订单数。',
    '2017年1月按签收日期统计已送达订单数。',
    '2017年1月按取消日期统计已取消订单数。',
    '2017年1月按下单时间和收货日期统计已送达订单数。',
    '2017年1月不要按收货日期统计已送达订单数。',
    '2017年1月按收货日期统计，按支付方式汇总支付总额。',
])
def test_unsupported_or_conflicting_date_basis_stops_before_sql(question):
    with pytest.raises(m.MetricPlanError):m.resolve_scope(question,[],CAT)


def test_date_basis_followup_can_inherit_or_explicitly_replace_the_field():
    history=['2017年2月按收货日期统计SP州已送达订单数。']
    inherited=m.resolve_scope('时间和地区不变，查询商品成交额。',history,CAT)
    changed=m.resolve_scope('时间和地区不变，改按下单日期统计已送达订单数。',history,CAT)
    assert (inherited['date_basis'],changed['date_basis'])==('delivery','purchase')
    assert inherited['period']==changed['period']==['2017-02','2017-03']
    assert inherited['state']==changed['state']=='SP'


def test_unconfirmed_date_basis_requires_a_new_field_in_followup():
    history=['2017年2月按付款时间统计支付总额。']
    with pytest.raises(m.MetricPlanError,match='日期口径'):
        m.resolve_scope('时间不变，查询订单数。',history,CAT)
    scope=m.resolve_scope('时间不变，改按下单日期统计订单数。',history,CAT)
    assert scope['period']==['2017-02','2017-03'] and scope['date_basis']=='purchase'


def test_payment_method_day_scope_fails_closed():
    with pytest.raises(m.MetricPlanError,match='日级'):m.resolve_scope('2018年1月3日至8日按支付方式汇总支付金额',[],CAT)

def test_native_table_uses_actual_columns_and_never_changes_data():
    data={'fields':['month','state','delivered_orders','gmv'],'data':[{'month':'2017-01','state':'SP','delivered_orders':2,'gmv':160}]}
    before=json.dumps(data,sort_keys=True)
    table=m.metric_table(data,CAT)
    assert [c['value'] for c in table['columns']]==data['fields']
    assert table['type']=='table' and json.dumps(data,sort_keys=True)==before
    assert m.metric_table({'fields':['gmv'],'data':[]},CAT)['columns'][0]['value']=='gmv'
    with pytest.raises(m.MetricPlanError):m.metric_table({'fields':['private_field']},CAT)

def test_group_cardinality_sentinel_cannot_be_published_as_complete():
    m.ensure_complete_result({'data':[{}]*1000})
    with pytest.raises(m.MetricPlanError,match='不完整'):m.ensure_complete_result({'data':[{}]*1001})
    assert 'LIMIT 5' in m.compile_plan(plan(['gmv'],['state'],5,'gmv'),m.resolve_scope('2017年1月前5个州',[],CAT),CAT)['sql']

def test_canonical_aov_name_cannot_be_changed_to_total_by_model(db):
    scope=m.resolve_scope('2017年1月支付客单价是多少？只给一个数值，不四舍五入。',[],CAT)
    p=m.parse_plan('{"metrics":["payments"],"dimensions":[],"sort_by":"aov"}',CAT,scope)
    sql=m.compile_plan(p,scope,CAT)['sql']
    assert db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchall()==[(95,)]
    assert 'ORDER BY' not in sql

def test_canonical_link_does_not_drop_multiple_requested_measures(db):
    scope=m.resolve_scope('2017年1月商品成交额和支付总额分别是多少',[],CAT)
    p=m.parse_plan('{"metrics":["gmv","payments"],"dimensions":[]}',CAT,scope)
    sql=m.compile_plan(p,scope,CAT)['sql']
    assert db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchall()==[(160,190)]

def test_canonical_link_respects_negated_name():
    assert m._literal_metric('不要支付客单价，查询支付总额',CAT)=='payments'

@pytest.mark.parametrize('raw',['{"metrics":["secret"],"dimensions":[]}', '{"metrics":["payments"],"dimensions":[],"sort_by":"secret"}'])
def test_literal_link_cannot_rescue_unknown_model_identifiers(raw):
    scope=m.resolve_scope('2017年1月支付客单价',[],CAT)
    with pytest.raises(m.MetricPlanError):m.parse_plan(raw,CAT,scope)


@pytest.fixture
def filtered_db(db):
    db.execute('ALTER TABLE business.order_metrics ADD COLUMN order_status TEXT')
    db.execute("UPDATE business.order_metrics SET order_status=CASE WHEN delivered_flag=1 THEN 'delivered' ELSE 'canceled' END")
    db.execute("UPDATE business.delivered_payments SET payment_type=CASE payment_type WHEN 'card' THEN 'credit_card' ELSE 'boleto' END")
    return db


def filtered_execute(db,question,wrong_metric='gmv',history=None):
    scope=m.resolve_scope(question,history or [],CAT)
    p=m.parse_plan(json.dumps({'metrics':[wrong_metric],'dimensions':[]}),CAT,scope)
    sql=m.compile_plan(p,scope,CAT)['sql']
    return db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchall(),sql,scope


def test_amount_is_a_predicate_not_the_requested_count(filtered_db):
    rows,sql,scope=filtered_execute(filtered_db,'2017年1月SP州，订单支付总额超过100BRL的已送达订单有多少？','payments')
    assert rows==[(1,)] and 'COUNT(*)' in sql and 'order_payment_total_brl > 100' in sql
    assert scope['metric_hint']=='orders'


@pytest.mark.parametrize('phrase',['除SP州以外','不包含SP州','SP州除外',"除了'SP'州以外"])
def test_excluding_state_never_becomes_state_equality(filtered_db,phrase):
    rows,sql,scope=filtered_execute(filtered_db,'2017年第一季度'+phrase+'的商品成交额是多少？')
    assert rows==[(40,)] and "customer_state <> 'SP'" in sql and scope['state'] is None


def test_negated_order_status_is_preserved(filtered_db):
    rows,sql,_=filtered_execute(filtered_db,'2017年1月，状态不是delivered的订单有多少单？','payments')
    assert rows==[(1,)] and "order_status <> 'delivered'" in sql and 'SUM(order_payment' not in sql


@pytest.mark.parametrize('phrase,expected',[
    ('已取消订单数',1),('取消的订单有多少单',1),('canceled订单数',1),
    ('未取消订单数',3),('非已取消订单数',3),('没有取消的订单数',3),('未被取消的订单数',3),
    ('not canceled订单数',3),('non_cancelled订单数',3),
    ('已发货订单数',1),('shipped订单数',1),
])
def test_plain_current_status_qualifies_the_order_count(filtered_db, phrase, expected):
    filtered_db.execute("INSERT INTO business.order_metrics(order_month,customer_state,delivered_flag,order_status) VALUES('2017-01','RJ',0,'shipped')")
    rows,sql,_=filtered_execute(filtered_db,'2017年1月'+phrase+'？')
    assert rows==[(expected,)] and 'order_status' in sql


def test_status_followup_replaces_then_clears_the_previous_status(filtered_db):
    first='2017年1月已取消订单数是多少？'
    second='时间不变，改查已发货订单数。'
    rows,sql,_=filtered_execute(filtered_db,second,history=[first])
    assert rows==[(0,)] and "order_status = 'shipped'" in sql and 'canceled' not in sql
    rows,sql,_=filtered_execute(filtered_db,'时间不变，不限定订单状态，查询订单数。',history=[first,second])
    assert rows==[(3,)] and 'order_status' not in sql


def test_total_after_excluding_canceled_orders_keeps_the_exclusion(filtered_db):
    rows,sql,_=filtered_execute(filtered_db,'2017年1月排除已取消订单后的全部订单量是多少？')
    assert rows==[(2,)] and "order_status <> 'canceled'" in sql


def test_cancellation_rate_keeps_all_order_statuses_in_the_denominator(filtered_db):
    scope=m.resolve_scope('2017年1月订单取消率是多少？',[],CAT)
    sql=m.compile_plan(m.parse_plan('{"metrics":["payments"],"dimensions":[]}',CAT,scope),scope,CAT)['sql']
    value=filtered_db.execute(sqlglot.transpile(sql,read='postgres',write='sqlite')[0]).fetchone()[0]
    assert value==pytest.approx(100/3) and 'order_status' not in sql


@pytest.mark.parametrize('question',[
    '2017年1月已取消和已发货订单数分别是多少？',
    '2017年1月已取消订单数和全部状态订单数分别是多少？',
    '2017年1月未取消和已取消的订单数分别是多少？',
    '2017年1月未发货订单数是多少？',
    '2017年1月不是未取消的订单数是多少？',
    '2017年1月不取消的订单数是多少？',
    '2017年1月not shipped订单数是多少？',
    '2017年1月not not canceled订单数是多少？',
    '2017年1月已取消订单占全部订单的比例是多少？',
])
def test_multiple_or_unconfirmed_lifecycle_statuses_require_clarification(question):
    with pytest.raises(m.MetricPlanError):m.resolve_scope(question,[],CAT)


@pytest.mark.parametrize('phrase',['未送达订单','没有送达的订单','订单状态不为delivered的订单','status is not delivered的订单','不包含delivered的订单','delivered以外的订单'])
def test_status_negation_variants_share_the_same_predicate(filtered_db,phrase):
    assert filtered_execute(filtered_db,'2017年1月'+phrase+'有多少单？')[0]==[(1,)]


def test_payment_filter_uses_payment_grain_without_grouping(filtered_db):
    rows,sql,scope=filtered_execute(filtered_db,'2017年1月信用卡（credit_card）支付记录的金额合计是多少？','gmv')
    assert rows==[(120,)] and 'business.delivered_payments' in sql and "payment_type = 'credit_card'" in sql
    assert 'GROUP BY' not in sql and 'order_goods_total_brl' not in sql and scope['metric_hint']=='payments'


def test_excluded_payment_method_changes_records_not_order_goods(filtered_db):
    rows,sql,_=filtered_execute(filtered_db,'2017年1月不含信用卡的支付记录金额合计是多少？')
    assert rows==[(70,)] and "payment_type <> 'credit_card'" in sql


@pytest.mark.parametrize('condition,operator,amount', [
    ('支付方式为信用卡', '=', 120),
    ('支付方式等于信用卡（credit_card）', '=', 120),
    ("payment_type = 'credit_card'", '=', 120),
    ("\"payment_type\" = 'CREDIT_CARD'", '=', 120),
    ('付款方式不等于信用卡', '<>', 70),
    ("payment_type != 'credit_card'", '<>', 70),
    ("payment_type is not 'credit_card'", '<>', 70),
])
def test_explicit_payment_comparison_controls_record_sum(filtered_db, condition, operator, amount):
    rows, sql, _ = filtered_execute(filtered_db, f'2017年1月{condition}，查询支付记录金额合计。')
    assert rows == [(amount,)] and f"payment_type {operator} 'credit_card'" in sql


@pytest.mark.parametrize('condition,error', [
    ('payment_type > credit_card', '比较方式'),
    ('`payment_type` > credit_card', '比较方式'),
    ("payment_type in ('credit_card')", '比较方式'),
    ("payment_type !~ '^credit_card$'", '比较方式'),
    ("payment_type ilike 'credit_card%'", '比较方式'),
    ('payment_type =', '支付方式'),
    ("payment_type = 'credit_card_extra'", '支付方式'),
    ("payment_type = 'credİt_card'", '支付方式'),
    ('只看credit_card_extra的', '支付方式'),
    ('不限payment_type_extra', '清除'),
    ('支付方式为信用卡（debit_card）', '冲突'),
    ('支付方式为信用卡分期', '支付方式'),
    ('不限付款方式，支付方式为信用卡', '清除'),
])
def test_invalid_payment_assignment_cannot_produce_a_record_sum(condition, error):
    with pytest.raises(m.MetricPlanError, match=error):
        m.resolve_scope(f'2017年1月{condition}，查询支付记录金额合计。', [], CAT)


@pytest.mark.parametrize('amount', ['这些订单的全部支付金额', '整单支付总额', '订单支付总额'])
def test_explicit_whole_order_amount_cannot_be_a_payment_method_subtotal(amount):
    with pytest.raises(m.MetricPlanError, match='整单.*支付记录'):
        m.resolve_scope(f'2017年1月使用信用卡的已送达订单，查询{amount}。', [], CAT)


def test_whole_order_amount_boundary_uses_effective_payment_filter(filtered_db):
    first = '2017年1月使用信用卡的已送达订单，查询支付记录金额合计。'
    with pytest.raises(m.MetricPlanError, match='整单.*支付记录'):
        m.resolve_scope('沿用筛选条件，查询这些订单的整单支付总额。', [first], CAT)
    rows, sql, _ = filtered_execute(filtered_db, '不限付款方式，查询订单支付总额。', 'payments', [first])
    assert rows == [(190,)] and 'business.order_metrics' in sql and 'payment_type' not in sql


@pytest.mark.parametrize('request_text', [
    '单笔支付金额超过60BRL的已送达订单，查询这些订单的全部支付金额。',
    '已送达订单中，单笔支付金额不少于50BRL或者低于20BRL，查询整单支付总额。',
    '已送达订单中，单笔支付金额超过60BRL，查询整单金额合计。',
    '按付款方式分组，查询已送达订单的整单付款总金额。',
])
def test_whole_order_total_refuses_a_payment_record_view(request_text):
    with pytest.raises(m.MetricPlanError, match='整单.*支付记录'):
        m.resolve_scope('2017年1月' + request_text, [], CAT)


@pytest.mark.parametrize('request_text', [
    '这批订单的支付总额是多少？',
    '这批已送达订单的支付总额是多少？',
    '上述订单的所有付款记录的金额合计是多少？',
    '沿用筛选条件，查询这些订单所有支付方式的支付金额合计。',
])
def test_order_reference_does_not_drop_the_record_filter(request_text):
    first = '2017年1月SP州已送达订单中，单笔支付金额超过60BRL，查询支付记录金额合计。'
    with pytest.raises(m.MetricPlanError, match='整单.*支付记录'):
        m.resolve_scope(request_text, [first], CAT)


@pytest.mark.parametrize('total_label', ['订单支付总额', '整单付款金额'])
def test_whole_order_total_requires_all_record_filters_to_be_cleared(filtered_db, total_label):
    first = '2017年1月SP州已送达订单中，支付方式为信用卡，单笔支付金额超过60BRL，查询支付记录金额合计。'
    method_clear = '不限付款方式，查询订单支付总额。'
    amount_clear = f'不限单笔支付金额，查询{total_label}。'
    for question in (method_clear, amount_clear):
        with pytest.raises(m.MetricPlanError, match='整单.*支付记录'):
            m.resolve_scope(question, [first], CAT)
    rows, sql, _ = filtered_execute(filtered_db, amount_clear, 'payments', [first, method_clear])
    assert rows == [(190,)] and 'SUM(order_payment_total_brl)' in sql and "customer_state = 'SP'" in sql


def test_model_cannot_reintroduce_payment_grain_after_record_filter_clear():
    first = '2017年1月已送达订单中，单笔支付金额超过60BRL，查询支付记录金额合计。'
    scope = m.resolve_scope('不限单笔支付金额，查询订单支付总额。', [first], CAT)
    proposed = m.parse_plan('{"metrics":["payments"],"dimensions":["payment_type"]}', CAT, scope)
    with pytest.raises(m.MetricPlanError, match='整单.*订单'):
        m.compile_plan(proposed, scope, CAT)


@pytest.mark.parametrize('ignored_amount', ['整单支付总额', '这批订单的全部支付金额'])
def test_negated_whole_order_total_preserves_requested_record_sum(filtered_db, ignored_amount):
    question = f'2017年1月已送达订单中，单笔支付金额超过60BRL，不查{ignored_amount}，查询支付记录金额合计。'
    rows, sql, _ = filtered_execute(filtered_db, question)
    assert rows == [(140,)] and 'SUM(payment_record_value_brl)' in sql


@pytest.mark.parametrize('op,value,expected',[('超过','120',0),('不低于','120',1),('小于','70',0),('不超过','70',1),('等于','70',1),('不等于','120',1),('至少','0',2)])
def test_numeric_comparison_boundaries_are_not_rounded_or_reversed(filtered_db,op,value,expected):
    q='2017年1月订单支付总额'+op+value+'BRL的已送达订单数是多少？'
    assert filtered_execute(filtered_db,q,'payments')[0]==[(expected,)]


def test_two_amount_conditions_are_both_applied(filtered_db):
    q='2017年1月订单支付总额大于60且支付总额小于100的已送达订单数是多少？'
    rows,sql,_=filtered_execute(filtered_db,q)
    assert rows==[(1,)] and 'order_payment_total_brl > 60' in sql and 'order_payment_total_brl < 100' in sql


def test_amount_filter_does_not_force_money_output(filtered_db):
    q='2017年1月订单支付总额超过100BRL的已送达订单商品成交额是多少？'
    assert filtered_execute(filtered_db,q,'payments')[0]==[(100,)]


def test_explicit_followup_inherits_complete_predicates(filtered_db):
    old='2017年第一季度排除SP州，订单支付总额超过40BRL的已送达订单有多少单？'
    q='沿用上一个筛选条件和时间，改查支付客单价。'
    rows,sql,scope=filtered_execute(filtered_db,q,'gmv',[old])
    assert rows==[(50,)] and scope['metric_hint']=='aov' and "customer_state <> 'SP'" in sql
    assert 'order_payment_total_brl > 40' in sql


def test_new_payment_filter_replaces_old_filter_in_followup(filtered_db):
    rows,sql,_=filtered_execute(filtered_db,'时间不变，改查非信用卡支付记录的金额合计。','gmv',['2017年1月借记卡支付金额合计是多少？'])
    assert rows==[(70,)] and 'debit_card' not in sql and "payment_type <> 'credit_card'" in sql


def test_explicit_clear_removes_only_the_requested_predicate(filtered_db):
    old='2017年1月订单支付总额超过100BRL的已送达订单数是多少？'
    rows,sql,_=filtered_execute(filtered_db,'时间不变，不限定订单支付总额，查询订单数。','gmv',[old])
    assert rows==[(2,)] and 'order_payment_total_brl >' not in sql and "order_status = 'delivered'" in sql
    old='2017年1月信用卡支付记录金额合计'
    rows,sql,_=filtered_execute(filtered_db,'时间不变，不限定支付方式，查询支付总额。','payments',[old])
    assert rows==[(190,)] and 'payment_type =' not in sql


def test_standalone_region_clear_keeps_amount_until_it_is_cleared(filtered_db):
    first = '2017年1月排除RJ州，订单支付总额超过100BRL的已送达订单数。'
    second = '不限客户州，查询订单数。'
    rows, sql, _ = filtered_execute(filtered_db, second, 'orders', [first])
    assert rows == [(1,)] and 'customer_state' not in sql and 'order_payment_total_brl > 100' in sql
    rows, sql, _ = filtered_execute(filtered_db, '不限订单支付总额，查询订单数。', 'payments', [first, second])
    assert rows == [(2,)] and "order_status = 'delivered'" in sql and 'order_payment_total_brl' not in sql


def test_clear_amount_phrase_cannot_replace_the_requested_count(filtered_db):
    rows, sql, _ = filtered_execute(filtered_db, '2017年1月不限订单支付总额，查询订单数。', 'payments')
    assert rows == [(3,)] and 'COUNT(*)' in sql and 'order_payment_total_brl' not in sql


@pytest.mark.parametrize('directive', ['时间不变，不限定单笔支付记录金额', '不限定 单笔支付记录金额', '不限制支付记录金额'])
def test_record_amount_clear_keeps_the_payment_method(filtered_db, directive):
    history = ['2017年1月SP州，信用卡单笔支付金额超过60BRL的已送达订单支付记录金额合计。']
    rows, sql, scope = filtered_execute(filtered_db, directive+'，查询支付总额。', 'payments', history)
    assert rows == [(120,)] and "payment_type = 'credit_card'" in sql
    assert not any(f['field'] == 'payment_record_value' for f in scope['filters'])


def test_payment_method_clear_preserves_record_amount_and_grain(filtered_db):
    history = ['2017年1月SP州，信用卡单笔支付金额超过60BRL的已送达订单支付记录金额合计。']
    rows, sql, _ = filtered_execute(filtered_db, '不限支付方式，查询支付记录金额合计。', 'payments', history)
    assert rows == [(140,)] and 'business.delivered_payments' in sql
    assert 'payment_record_value_brl > 60' in sql and 'payment_type' not in sql


def test_amount_clear_and_state_grouping_preserve_excluded_state(filtered_db):
    history = ['2017年第一季度排除SP州，（订单支付总额小于60BRL或大于100BRL）的已送达订单数。']
    q = '时间不变，不限订单支付总额，按客户州统计订单数。'
    rows, sql, scope = filtered_execute(filtered_db, q, 'orders', history)
    assert rows == [('RJ', 1)] and "customer_state <> 'SP'" in sql
    assert 'order_payment_total_brl' not in sql and not scope.get('or_filters')
    assert filtered_execute(filtered_db, '时间不变，查询订单数。', 'orders', history+[q])[0] == [(1,)]


def test_clear_two_named_fields_retains_the_delivered_scope(filtered_db):
    history = ['2017年1月SP州，订单支付总额超过100BRL的已送达订单数。']
    rows, sql, _ = filtered_execute(filtered_db, '不限州，不限订单支付总额，查询订单数。', 'orders', history)
    assert rows == [(2,)] and "order_status = 'delivered'" in sql
    assert 'customer_state' not in sql and 'order_payment_total_brl' not in sql


def test_category_clear_retains_an_existing_state_exclusion(category_db):
    history = ['2017年第一季度排除SP州，商品品类为beleza_saude的商品成交额。']
    rows, sql, _ = filtered_execute(category_db, '不限定商品品类，查询商品成交额。', 'gmv', history)
    assert rows == [(40,)] and "customer_state <> 'SP'" in sql and 'product_category_name' not in sql


@pytest.mark.parametrize('question', [
    '不限客户州，客户州为SP，查询订单数。',
    '不限定订单状态，订单状态为已取消，查询订单数。',
    '不限支付方式，只看信用卡，查询支付总额。',
    '不限订单支付总额，订单支付总额超过100BRL的已送达订单数。',
    '不限订单支付总额和客户州，查询订单数。',
    '不限制配送状态，查询订单数。',
    '不是不限州，查询订单数。',
])
def test_conflicting_or_ambiguous_clear_requires_clarification(question):
    with pytest.raises(m.MetricPlanError, match='清除|逐项|筛选字段'):
        m.resolve_scope('2017年1月'+question, [], CAT)


def test_status_clear_does_not_silently_remove_a_dependent_amount_bound():
    history = ['2017年1月SP州，订单支付总额超过100BRL的已送达订单数。']
    with pytest.raises(m.MetricPlanError, match='已送达'):
        m.resolve_scope('不限定订单状态，查询订单数。', history, CAT)


def test_generic_amount_clear_requires_grain_when_a_record_bound_exists():
    history = ['2017年1月信用卡单笔支付金额超过60BRL的已送达订单支付记录金额合计。']
    with pytest.raises(m.MetricPlanError, match='单笔支付记录金额'):
        m.resolve_scope('不限金额，查询支付总额。', history, CAT)


def test_ambiguous_removal_is_not_compiled_as_value_exclusion():
    with pytest.raises(m.MetricPlanError):m.resolve_scope('时间不变，去掉信用卡筛选，支付总额多少？',['2017年1月信用卡支付总额'],CAT)


def test_cleared_filter_does_not_return_on_the_next_followup(filtered_db):
    history=['2017年1月订单支付总额超过100BRL的已送达订单数是多少？','时间不变，不限定订单支付总额，查询订单数。']
    rows,sql,_=filtered_execute(filtered_db,'沿用筛选条件，查询订单数。','gmv',history)
    assert rows==[(2,)] and 'order_payment_total_brl >' not in sql


@pytest.mark.parametrize('question,history',[
 ('2017年1月状态不是delivered，订单支付总额超过100的订单数是多少？',[]),
 ('时间不变，不限定订单状态，查询订单数。',['2017年1月已送达订单支付总额超过100的订单数是多少？']),
])
def test_order_amount_threshold_cannot_use_undefined_status_totals(question,history):
    with pytest.raises(m.MetricPlanError,match='已送达'):m.resolve_scope(question,history,CAT)


@pytest.mark.parametrize('question',[
 '2017年1月使用PayPal支付的金额是多少？',
 '2017年1月单笔支付金额超过90BRL的金额合计是多少？',
 '2017年1月商品成交额大于100BRL的订单数是多少？',
 '2017年1月订单支付总额超过三百的已送达订单有多少？',
 '2017年1月订单支付总额>NaN的已送达订单有多少？',
 '2017年1月订单支付总额超过100或者单笔支付金额低于20的已送达订单有多少？',
 '2017年1月信用卡支付的订单数是多少？',
 '2017年1月按实际送达日期统计信用卡支付金额',
 '2017年1月5日信用卡支付金额合计',
])
def test_unsupported_filters_are_explicit_not_silently_dropped(question):
    with pytest.raises(m.MetricPlanError):m.resolve_scope(question,[],CAT)


@pytest.mark.parametrize('item',[
 {'field':'state','op':'ne','value':"SP' OR 1=1 --"},
 {'field':'order_payment_total','op':'gt','value':'1;DROP TABLE orders'},
 {'field':'order_payment_total','op':'gt','value':True},
 {'field':'order_status','op':'OR','value':'delivered'},
 {'field':'payment_type','op':'eq','value':'unknown_method'},
 {'field':'category','op':'eq','value':"beleza_saude' OR 1=1 --"},
 {'field':'hidden_column','op':'eq','value':'x'},
])
def test_filter_ids_values_and_operators_are_checked_before_compilation(item):
    scope=m.resolve_scope('2017年1月',[],CAT);scope['filters']=[item]
    with pytest.raises(m.MetricPlanError):m.compile_plan(plan(['orders']),scope,CAT)


def test_non_delivered_amount_and_cross_grain_threshold_do_not_return_fake_nulls():
    q='2017年1月未送达订单的商品成交额是多少？'
    scope=m.resolve_scope(q,[],CAT)
    with pytest.raises(m.MetricPlanError):m.compile_plan(m.parse_plan('{"metrics":["gmv"],"dimensions":[]}',CAT,scope),scope,CAT)
    q='2017年1月按商品品类统计订单支付总额超过10BRL的已送达订单商品成交额'
    scope=m.resolve_scope(q,[],CAT)
    with pytest.raises(m.MetricPlanError):m.compile_plan(m.parse_plan('{"metrics":["gmv"],"dimensions":["category"]}',CAT,scope),scope,CAT)


@pytest.mark.parametrize('negative',['不使用','未使用','没用','没有采用','不采用','不通过','不是使用','without ','not using '])
def test_payment_polarity_covers_negative_verbs(filtered_db,negative):
    rows,sql,_=filtered_execute(filtered_db,'2017年1月已送达订单中'+negative+'信用卡的支付记录金额合计是多少？')
    assert rows==[(70,)] and "payment_type <> 'credit_card'" in sql


@pytest.mark.parametrize('phrase',['不是不使用信用卡','不排除信用卡','不太想用信用卡','不使用非信用卡'])
def test_unresolved_payment_polarity_cannot_become_affirmative(phrase):
    with pytest.raises(m.MetricPlanError,match='否定'):m.resolve_scope('2017年1月'+phrase+'支付记录金额合计',[],CAT)


@pytest.mark.parametrize('outputs,expected',[
 ('订单数和商品成交额',[(1,40)]),('商品成交额和订单数',[(40,1)]),
 ('商品成交额以及订单数',[(40,1)]),('订单数、商品成交额',[(1,40)]),
])
def test_all_requested_filtered_outputs_and_order_are_preserved(filtered_db,outputs,expected):
    q='2017年第一季度排除SP州，已送达'+outputs+'分别是多少？'
    rows,sql,scope=filtered_execute(filtered_db,q,'payments')
    assert rows==expected and len(scope['metric_hints'])==2
    raw=json.dumps({'metrics':['payments'],'dimensions':[]})
    p=m.parse_plan(raw,CAT,scope)
    assert p['metrics']==scope['metric_hints']
    with pytest.raises(m.MetricPlanError,match='输出指标'):m.compile_plan(plan(['gmv']),scope,CAT)


@pytest.mark.parametrize('outputs',['订单数和运费合计','运费合计和订单数','订单数和商品成交额以及运费合计','订单数、商品成交额、支付总额和支付客单价'])
def test_parallel_output_items_cannot_be_silently_ignored(outputs):
    with pytest.raises(m.MetricPlanError,match='输出|指标'):m.resolve_scope('2017年1月排除SP州，已送达'+outputs+'分别多少？',[],CAT)


def test_three_explicit_outputs_without_filters_keep_all_columns(filtered_db):
    rows,sql,scope=filtered_execute(filtered_db,'2017年1月已送达订单数、商品成交额和支付总额分别是多少？')
    assert rows==[(2,160,190)] and scope['metric_hints']==['delivered_orders','gmv','payments']
    with pytest.raises(m.MetricPlanError,match='三个指标'):m.resolve_scope('2017年1月已送达订单数、商品成交额、支付总额和支付客单价分别是多少？',[],CAT)


def test_amount_filter_is_masked_before_complete_output_linking(filtered_db):
    q='2017年1月订单支付总额超过100的已送达订单，返回订单数、商品成交额。'
    rows,sql,scope=filtered_execute(filtered_db,q,'payments')
    assert rows==[(1,100)] and scope['metric_hints']==['orders','gmv']
    assert 'order_payment_total_brl > 100' in sql


def test_mixed_status_counts_keep_distinct_formulas_and_output_order(filtered_db):
    q='2017年第一季度排除SP州，已送达订单数和全部状态订单量分别是多少？'
    rows,sql,scope=filtered_execute(filtered_db,q,'payments')
    assert rows==[(1,2)] and scope['metric_hints']==['delivered_orders','orders']
    assert 'delivered_flag = 1' not in sql


def test_delivered_count_is_not_all_non_cancelled_orders(filtered_db):
    filtered_db.execute("INSERT INTO business.order_metrics(order_month,customer_state,delivered_flag,order_status) VALUES('2017-01','RJ',0,'shipped')")
    rows,sql,_=filtered_execute(filtered_db,'2017年1月状态不是canceled的已送达订单数是多少？')
    assert rows==[(2,)]


def test_third_turn_preserves_the_resolved_relative_month(filtered_db):
    history=['2017年2月支付总额是多少？','上个月支付总额是多少？']
    rows,sql,scope=filtered_execute(filtered_db,'时间不变，改查商品成交额。','gmv',history)
    assert scope['period']==['2017-01','2017-02'] and rows==[(160,)]


@pytest.mark.parametrize('question', [
    '上个月已送达订单数是多少？',
    '只改时间到2017年1月，查询已送达订单数。',
    '换到2017年1月，查询已送达订单数。',
    '把时间切到2017年1月，查询已送达订单数。',
])
def test_time_change_preserves_amount_and_excluded_state(filtered_db, question):
    history = ['2017年2月排除RJ州，订单支付总额超过80BRL的已送达订单数。']
    rows, sql, scope = filtered_execute(filtered_db, question, 'delivered_orders', history)
    assert rows == [(1,)] and scope['period'] == ['2017-01', '2017-02']
    assert "customer_state <> 'RJ'" in sql and 'order_payment_total_brl > 80' in sql


def test_next_month_and_recent_window_keep_the_confirmed_scope(filtered_db):
    first = '2017年1月RJ州，订单支付总额超过40BRL的已送达订单数。'
    second = '下个月已送达订单数是多少？'
    rows, _, scope = filtered_execute(filtered_db, second, 'delivered_orders', [first])
    assert rows == [(1,)] and scope['period'] == ['2017-02', '2017-03']
    rows, sql, scope = filtered_execute(filtered_db, '最近两个月已送达订单数是多少？', 'delivered_orders', [first, second])
    assert rows == [(1,)] and scope['period'] == ['2017-01', '2017-03']
    assert "customer_state = 'RJ'" in sql and 'order_payment_total_brl > 40' in sql


def test_explicit_relative_anchor_starts_its_own_filter_scope(filtered_db):
    history = ['2017年2月排除RJ州，订单支付总额超过80BRL的已送达订单数。']
    question = '以2017年2月为基准，统计上个月已送达订单数。'
    rows, sql, _ = filtered_execute(filtered_db, question, 'delivered_orders', history)
    assert rows == [(2,)] and 'customer_state' not in sql and 'order_payment_total_brl' not in sql


@pytest.mark.parametrize('question,history', [
    ('下个月订单数是多少？', []),
    ('下个月订单数是多少？', ['2017年第一季度订单数是多少？']),
    ('上个月和下个月订单数是多少？', ['2017年2月订单数是多少？']),
    ('只改时间，查询订单数。', ['2017年2月订单数是多少？']),
    ('换到六月，查询订单数。', ['2017年2月订单数是多少？']),
])
def test_time_change_without_one_resolved_period_requires_clarification(question, history):
    with pytest.raises(m.MetricPlanError, match='时间|月份'):
        m.resolve_scope(question, history, CAT)


def test_time_correction_uses_the_latest_valid_non_date_filters(filtered_db):
    history = ['2017年1月SP州，订单支付总额超过80BRL的已送达订单数。',
               '2017年13月RJ州，订单支付总额超过40BRL的已送达订单数。']
    rows, sql, _ = filtered_execute(filtered_db, '只改时间到2017年2月，查询已送达订单数。', 'delivered_orders', history)
    assert rows == [(1,)] and "customer_state = 'RJ'" in sql and 'order_payment_total_brl > 40' in sql


@pytest.mark.parametrize('second', ['沿用筛选条件，时间改为全部历史，查询已送达订单数。', '换到全部历史，查询已送达订单数。'])
def test_explicit_all_history_retains_filters_and_can_be_inherited(filtered_db, second):
    first = '2017年1月订单支付总额超过40BRL的已送达订单数。'
    for question, history in [(second, [first]), ('时间不变，查询已送达订单数。', [first, second])]:
        rows, sql, scope = filtered_execute(filtered_db, question, 'delivered_orders', history)
        assert rows == [(3,)] and scope['period'] is None and 'order_month' not in sql
        assert 'order_payment_total_brl > 40' in sql


@pytest.mark.parametrize('condition', [
    '客户州为ZZ', '州代码=SP2', 'customer_state=XX', '客户州为圣保罗', '客户州>SP', 'SP2州',
    '客户州为SP且客户州不等于SP',
])
def test_invalid_explicit_state_comparison_cannot_widen_the_scope(condition):
    with pytest.raises(m.MetricPlanError, match='州代码'):
        m.resolve_scope('2017年2月'+condition+'，查询商品成交额。', [], CAT)


@pytest.mark.parametrize('condition', ['客户州不等于SP', "customer_state != 'sp'", '州代码 <> "SP"'])
def test_explicit_state_inequality_remains_exclusion(filtered_db, condition):
    rows, sql, _ = filtered_execute(filtered_db, '2017年第一季度'+condition+'，查询商品成交额。')
    assert rows == [(40,)] and "customer_state <> 'SP'" in sql


@pytest.mark.parametrize('question', [
    '2017年第一季度按客户州为维度统计已送达订单数。',
    '2017年第一季度按客户州：统计已送达订单数。',
    '2017年7月商品成交额最高的5个客户州是哪些？按金额降序返回州、金额。',
    '2017年11月商品成交额最高的4个客户州是什么？按金额降序返回州和金额。',
])
def test_state_dimension_phrase_remains_a_grouping(question):
    scope = m.resolve_scope(question, [], CAT)
    assert scope['grouping_override'] == ['state']


def test_unconfirmed_state_assignment_can_be_corrected_without_losing_time(filtered_db):
    first = '2017年2月客户州代码=SP2，查询商品成交额。'
    with pytest.raises(m.MetricPlanError, match='地区筛选'):
        m.resolve_scope('时间不变，查询商品成交额。', [first], CAT)
    rows, sql, scope = filtered_execute(filtered_db, '改查客户州为RJ，时间不变，查询商品成交额。', 'gmv', [first])
    assert rows == [(40,)] and scope['period'] == ['2017-02', '2017-03'] and "customer_state = 'RJ'" in sql


@pytest.mark.parametrize('phrase',['不属于SP州','不在SP州','并非来自SP州'])
def test_region_negative_verbs_cannot_become_positive_state(filtered_db,phrase):
    rows,sql,_=filtered_execute(filtered_db,'2017年第一季度'+phrase+'的商品成交额是多少？')
    assert rows==[(40,)] and "customer_state <> 'SP'" in sql


def test_ambiguous_region_negative_is_explicit():
    with pytest.raises(m.MetricPlanError,match='否定|地区'):m.resolve_scope('2017年1月不排除SP州的商品成交额',[],CAT)


def test_payment_filtered_order_count_deduplicates_payment_records(filtered_db):
    filtered_db.execute('ALTER TABLE business.delivered_payments ADD COLUMN order_id TEXT')
    filtered_db.execute("UPDATE business.delivered_payments SET order_id=CASE WHEN payment_type='credit_card' THEN 'O1' ELSE 'O2' END")
    rows,sql,_=filtered_execute(filtered_db,'2017年1月已送达且使用信用卡支付的不同订单有多少单？')
    assert rows==[(1,)] and 'COUNT(DISTINCT order_id)' in sql and 'business.delivered_payments' in sql


def test_payment_order_count_requires_explicit_or_inherited_delivered_scope(filtered_db):
    with pytest.raises(m.MetricPlanError,match='已送达'):m.resolve_scope('2017年1月全部状态信用卡订单数是多少？',[],CAT)
    scope=m.resolve_scope('2017年1月按支付方式统计订单数',[],CAT)
    with pytest.raises(m.MetricPlanError,match='已送达'):m.compile_plan(plan(['orders'],['payment_type']),scope,CAT)
    filtered_db.execute('ALTER TABLE business.delivered_payments ADD COLUMN order_id TEXT')
    filtered_db.execute("UPDATE business.delivered_payments SET order_id=CASE WHEN payment_type='credit_card' THEN 'O1' ELSE 'O2' END")
    q='时间不变，改查订单数。';history=['2017年1月已送达订单中使用信用卡的支付记录金额合计']
    assert filtered_execute(filtered_db,q,'orders',history)[0]==[(1,)]


def test_negative_payment_order_count_is_absence_not_any_other_record(filtered_db):
    filtered_db.execute('ALTER TABLE business.order_metrics ADD COLUMN order_id TEXT')
    filtered_db.execute("UPDATE business.order_metrics SET order_id='O'||rowid")
    filtered_db.execute("INSERT INTO business.order_metrics(order_id,order_month,customer_state,delivered_flag,order_status) VALUES('O5','2017-01','SP',1,'delivered')")
    filtered_db.execute('ALTER TABLE business.delivered_payments ADD COLUMN order_id TEXT')
    filtered_db.execute("UPDATE business.delivered_payments SET order_id=CASE WHEN payment_type='credit_card' THEN 'O1' ELSE 'O2' END")
    filtered_db.execute("INSERT INTO business.delivered_payments(order_month,customer_state,payment_type,payment_record_value_brl,order_id) VALUES('2017-01','SP','boleto',5,'O1')")
    rows,sql,scope=filtered_execute(filtered_db,'2017年1月已送达订单中不使用信用卡支付的不同订单有多少单？')
    assert rows==[(2,)] and 'NOT EXISTS' in sql and 'business.order_metrics' in sql
    compiled=m.compile_plan(m.parse_plan('{"metrics":["orders"],"dimensions":[]}',CAT,scope),scope,CAT)
    assert set(compiled['tables'])=={'order_metrics','delivered_payments'}
    spec=importlib.util.spec_from_file_location('gap_grounding',ROOT/'backend/apps/db/sql_grounding.py')
    grounding=importlib.util.module_from_spec(spec);spec.loader.exec_module(grounding)
    schema='CREATE TABLE business.order_metrics(order_id TEXT,order_month TEXT,order_status TEXT,delivered_flag INTEGER); CREATE TABLE business.delivered_payments(order_id TEXT,payment_type TEXT);'
    grounding.validate_sql_grounding(sql,schema,dialect='postgres')
    with pytest.raises(grounding.SQLGroundingError):grounding.validate_sql_grounding(sql,schema.split(';')[0],dialect='postgres')


@pytest.fixture
def mixed_payment_db(filtered_db):
    filtered_db.execute('ALTER TABLE business.order_metrics ADD COLUMN order_id TEXT')
    filtered_db.execute("UPDATE business.order_metrics SET order_id='O'||rowid")
    filtered_db.executemany(
        "INSERT INTO business.order_metrics(order_id,order_month,customer_state,delivered_flag,order_status) "
        "VALUES(?,'2017-01','SP',1,'delivered')", [('O5',), ('O6',)])
    filtered_db.execute('ALTER TABLE business.delivered_payments ADD COLUMN order_id TEXT')
    filtered_db.execute("UPDATE business.delivered_payments SET order_id=CASE WHEN payment_type='credit_card' THEN 'O1' ELSE 'O2' END")
    filtered_db.executemany(
        "INSERT INTO business.delivered_payments(order_month,customer_state,order_id,payment_type,payment_record_value_brl) "
        "VALUES('2017-01','SP',?,?,?)",
        [('O1', 'boleto', 5), ('O2', 'voucher', 10), ('O6', 'credit_card', 60), ('O6', 'boleto', 25)])
    return filtered_db


@pytest.mark.parametrize('qualifier', [
    '有非信用卡支付记录',
    '至少有一笔非信用卡支付记录',
    '存在付款方式不等于信用卡的支付记录',
])
def test_explicit_payment_record_presence_counts_mixed_orders(mixed_payment_db, qualifier):
    question = f'2017年1月{qualifier}的已送达订单数。'
    rows, sql, _ = filtered_execute(mixed_payment_db, question)
    assert rows == [(3,)] and 'COUNT(DISTINCT order_id)' in sql and "payment_type <> 'credit_card'" in sql
    assert filtered_execute(mixed_payment_db, '那支付记录金额合计呢？', history=[question])[0] == [(110,)]


@pytest.mark.parametrize('qualifier', ['没有信用卡支付记录', '从未有信用卡付款记录', '不存在任何信用卡支付记录'])
def test_explicit_payment_record_absence_includes_orders_without_records(mixed_payment_db, qualifier):
    question = f'2017年1月{qualifier}的已送达订单数。'
    rows, sql, _ = filtered_execute(mixed_payment_db, question)
    assert rows == [(2,)] and 'NOT EXISTS' in sql and "excluded_payment.payment_type = 'credit_card'" in sql
    assert filtered_execute(mixed_payment_db, '这些订单的支付记录金额合计是多少？', history=[question])[0] == [(80,)]


@pytest.mark.parametrize('condition,reason', [
    ('有两笔非信用卡支付记录', '笔数'),
    ('恰好一笔非信用卡支付记录', '笔数'),
    ('只有非信用卡支付记录', '只有'),
    ('都是非信用卡支付记录', '只有'),
    ('不是有非信用卡支付记录', '不确定'),
    ('没有任何非信用卡支付记录', '不存在'),
    ('没有付款方式不等于信用卡的支付记录', '不存在'),
    ('有非信用卡支付记录且没有信用卡支付记录', '同时'),
])
def test_unresolved_payment_record_quantifiers_do_not_become_order_exclusions(condition, reason):
    with pytest.raises(m.MetricPlanError, match=reason):
        m.resolve_scope(f'2017年1月{condition}的已送达订单数。', [], CAT)


@pytest.mark.parametrize('anchor, followup', [
    ('2017年2月', '那上个月呢？'),
    ('2016年12月', '那么，下个月呢？'),
    ('2018年1月', '去年同期呢？'),
    ('2018-01', '那上年同月呢？'),
    ('2017年12月', '那同年1月份呢？'),
    ('2017年9月', '同年01月呢？'),
    ('2017年6月', '换成同年1月呢？'),
])
def test_month_followup_preserves_confirmed_population_and_metric(filtered_db, anchor, followup):
    first = f'{anchor}SP州，订单支付总额超过100BRL的已送达订单有多少单？'
    rows, sql, scope = filtered_execute(filtered_db, followup, 'payments', [first])
    assert rows == [(1,)] and scope['period'] == ['2017-01', '2017-02']
    assert "order_payment_total_brl > 100" in sql and "order_status = 'delivered'" in sql
    assert "customer_state = 'SP'" in sql


@pytest.mark.parametrize('question', ['换成下个月的商品成交额', '那下个月的商品成交额呢？'])
def test_month_followup_rollover_and_next_turn_change_the_measure(filtered_db, question):
    first = '2016年12月SP州，订单支付总额超过100BRL的已送达订单数。'
    rows, _, scope = filtered_execute(filtered_db, question, 'orders', [first])
    assert rows == [(100,)] and scope['period'] == ['2017-01','2017-02']
    rows, sql, scope = filtered_execute(filtered_db, '那上个月呢？', 'orders', [first, question])
    assert rows == [(None,)] and scope['period'] == ['2016-12','2017-01']
    assert 'SUM(order_goods_total_brl)' in sql and 'order_payment_total_brl > 100' in sql


def test_month_followup_named_month_uses_latest_derived_year_and_full_history(filtered_db):
    first = '2018年3月SP州，订单支付总额超过100BRL的已送达订单数。'
    sequence = [first, '去年同期呢？', '那同年12月份呢？', '那上个月呢？', '那商品成交额呢？']
    rows, _, scope = filtered_execute(filtered_db, '那同年1月份呢？', 'payments', sequence)
    assert rows == [(100,)] and scope['period'] == ['2017-01', '2017-02']
    assert m.resolve_scope('那同年12月份呢？', [first], CAT)['period'] == ['2018-12', '2019-01']
    assert m.resolve_scope('那同年12月份呢？', sequence[:2], CAT)['period'] == ['2017-12', '2018-01']


def test_month_followup_changes_output_after_month_and_retains_delivery_month(filtered_db):
    first = '2018年2月SP州，按实际送达日期统计订单支付总额超过100BRL的已送达订单数。'
    rows, sql, scope = filtered_execute(filtered_db, '去年同期的商品成交额呢？', 'orders', [first])
    assert rows == [(100,)] and scope['period'] == ['2017-02','2017-03']
    assert "delivery_month >= '2017-02'" in sql and 'order_payment_total_brl > 100' in sql
    rows, _, _ = filtered_execute(filtered_db, '那同年2月份的支付客单价呢？', 'orders', [first, '去年同期呢？'])
    assert rows == [(120,)]


@pytest.mark.parametrize('term, expected', [
    ('已送达订单数', 2), ('订单有多少单', 3), ('支付总额', 190), ('商品成交额', 160), ('支付客单价', 95),
])
def test_month_followup_rejects_model_added_dimensions_or_wrong_measure(filtered_db, term, expected):
    followup = '上月呢？'
    history = [f'2017年2月，{term}？']
    scope = m.resolve_scope(followup, history, CAT)
    raw = '{"metrics":["buyers"],"dimensions":["state"],"top":1,"sort_by":"buyers"}'
    sql = m.compile_plan(m.parse_plan(raw, CAT, scope), scope, CAT)['sql']
    assert filtered_db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0]).fetchall() == [(expected,)]
    assert 'GROUP BY' not in sql and 'LIMIT' not in sql


def test_month_followup_changes_measure_in_a_short_unfiltered_request(filtered_db):
    history = ['2017年2月支付总额是多少？']
    rows, _, _ = filtered_execute(filtered_db, '那上个月的已送达订单数呢？', 'orders', history)
    assert rows == [(2,)]


def test_month_followup_preserves_payment_count_grain(mixed_payment_db):
    history = ['2017年2月SP州，使用代金券支付的已送达订单数。', '那支付了多少笔？']
    rows, sql, _ = filtered_execute(mixed_payment_db, '上个月呢？', 'orders', history)
    assert rows == [(1,)] and 'COUNT(*) AS payment_records' in sql and "payment_type = 'voucher'" in sql


@pytest.mark.parametrize('question', [
    '那上个月呢？', '下个月的商品成交额呢？', '去年同期呢？', '那12月份呢？',
])
@pytest.mark.parametrize('history', [[], ['2017年第一季度订单数'], ['2017年2月6日订单数'], ['全部历史订单数']])
def test_month_followup_requires_a_confirmed_single_month(question, history):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(question, history, CAT)


@pytest.mark.parametrize('history', [
    ['2017年2月，支付总额和商品成交额分别是多少？'],
    ['2017年2月按客户州统计支付总额。'],
    ['2017年2月商品成交额最高的5个客户州。'],
    ['2017年2月订单数。', '2017年3月净利润多少？'],
    ['2017年2月订单数。', '去年同期增长多少？'],
    ['2017年2月订单数。', '那13月份呢？'],
    ['2017年2月订单数。', '那上个月和下个月呢？'],
])
def test_month_followup_does_not_choose_between_ambiguous_or_stale_outputs(history):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('那上个月呢？', history, CAT)


@pytest.mark.parametrize('question', [
    '去年同期增长率呢？', '那比去年同期增长了多少？', '那同比呢？', '上月环比呢？', '上个月和去年同期对比。',
    '去年同期和上月呢？', '那12月和1月呢？', '那上个月初呢？', '那本月呢？', '那去年呢？', '那13月份呢？',
    '那上个月到本月的商品成交额？', '今年同期呢？', '上个月和2017年11月的订单数。',
])
def test_month_followup_refuses_comparisons_or_incomplete_ranges(question):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(question, ['2018年1月RJ州支付总额'], CAT)


@pytest.mark.parametrize('question', [
    '那十二月份呢？', '上个月之前的订单数', '上个月的前3天商品成交额呢？', '从上月开始的订单数',
    '比去年同期多多少单？', '去年同期支付总额变化多少？', '上个月的商品成交额增加了多少？',
    '那上个月和12月份呢？', '那下个季度呢？', '那上个月或者上上个月呢？',
])
def test_month_followup_cannot_truncate_unknown_range_or_comparison(question):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(question, ['2018年1月RJ州支付总额'], CAT)


@pytest.mark.parametrize('question', ['那2017年1月呢？', '换成2017年1月呢？', '那2017-01呢？'])
def test_month_followup_explicit_year_corrects_month_without_dropping_filters(filtered_db, question):
    history = ['2018年1月SP州，订单支付总额超过100BRL的已送达订单数。']
    rows, sql, _ = filtered_execute(filtered_db, question, 'payments', history)
    assert rows == [(1,)] and 'order_payment_total_brl > 100' in sql


def test_month_followup_rejects_invalid_state_attached_to_iso_month():
    with pytest.raises(m.MetricPlanError, match='州'):
        m.resolve_scope('上个月呢？', ['2017-02XX州订单数'], CAT)


@pytest.mark.parametrize('text, corrected, following', [
    ('那12月份呢？', 1, 0), ('换成7月呢？', 1, 0), ('12月呢？', 1, 0),
    # Only the date is missing. Correcting it keeps an explicitly named new
    # output, including SUM's NULL rather than COUNT's 0 for an empty month.
    ('那 7 月的商品成交额呢？', 100, None),
])
def test_month_followup_does_not_guess_the_year_or_reuse_stale_anchor(filtered_db, text, corrected, following):
    first = '2018年1月SP州，订单支付总额超过100BRL的已送达订单数。'
    with pytest.raises(m.MetricPlanError, match='年份|年月'):
        m.resolve_scope(text, [first], CAT)
    history = [first, text]
    for followup in ['下个月呢？', '去年同期呢？', '那同年2月呢？', '那商品成交额呢？']:
        with pytest.raises(m.MetricPlanError):
            m.resolve_scope(followup, history, CAT)
    rows, sql, _ = filtered_execute(filtered_db, '2017年1月', 'payments', history)
    assert rows == [(corrected,)] and 'order_payment_total_brl > 100' in sql
    rows, _, scope = filtered_execute(filtered_db, '那下个月呢？', 'payments', history + ['2017年1月'])
    assert rows == [(following,)] and scope['period'] == ['2017-02','2017-03']


@pytest.mark.parametrize('start, question, count, state_filter', [
    ('排除SC州', '上个月呢？', 2, "customer_state <> 'SC'"),
    ('排除SC州', '那上个月全部州呢？', 3, None),
    ('SP州', '换成GO州，上个月呢？', 1, "customer_state = 'GO'"),
    ('SP州', '那上个月换成GO州呢？', 1, "customer_state = 'GO'"),
    ('SP州', '那上个月排除SC州呢？', 2, "customer_state <> 'SC'"),
    ('SP州', '那上个月不限客户州呢？', 3, None),
])
def test_month_followup_retains_predicates_after_region_change(filtered_db, start, question, count, state_filter):
    filtered_db.executemany('INSERT INTO business.order_metrics(order_month,customer_state,delivered_flag,'
        "order_status,order_payment_total_brl) VALUES('2017-01',?,1,'delivered',?)",
        [('SC',150),('GO',130),('GO',30)])
    first = f'2017年2月{start}，订单支付总额超过100BRL的已送达订单数。'
    rows, sql, _ = filtered_execute(filtered_db, question, 'payments', [first])
    assert rows == [(count,)] and 'order_payment_total_brl > 100' in sql
    assert (state_filter in sql) if state_filter else ('customer_state' not in sql)
    rows, _, _ = filtered_execute(filtered_db, '那支付总额呢？', 'orders', [first, question])
    assert rows == [({1:130,2:250,3:400}[count],)]


def test_month_followup_cannot_apply_a_delivered_threshold_to_all_statuses():
    first = '2018年1月SP州，订单支付总额超过100BRL的已送达订单数。'
    with pytest.raises(m.MetricPlanError, match='状态'):
        m.resolve_scope('去年同期全部状态订单数呢？', [first], CAT)


@pytest.mark.parametrize('region, count, expectation', [
    ('那全部州呢？', 2, None), ('那换成GO州呢？', 1, "customer_state = 'GO'"),
    ('排除SC州呢？', 2, "customer_state <> 'SC'"),
])
def test_month_followup_region_only_turn_keeps_the_derived_month(filtered_db, region, count, expectation):
    filtered_db.execute("INSERT INTO business.order_metrics(order_month,customer_state,delivered_flag,"
        "order_status,order_payment_total_brl) VALUES('2017-01','GO',1,'delivered',130)")
    history = ['2017年2月SP州，订单支付总额超过100BRL的已送达订单数。', '那上个月呢？']
    rows, sql, scope = filtered_execute(filtered_db, region, 'payments', history)
    assert rows == [(count,)] and scope['period'] == ['2017-01','2017-02']
    assert (expectation in sql) if expectation else ('customer_state' not in sql)
    rows, sql, scope = filtered_execute(filtered_db, '那下个月呢？', 'payments', history + [region])
    assert rows == [(0,)] and 'order_payment_total_brl > 100' in sql
    assert (expectation in sql) if expectation else ('customer_state' not in sql)


@pytest.mark.parametrize('question', ['那上个月，其他条件不变呢？', '那上个月，改到SP州，其他不变呢？'])
def test_month_followup_with_explicit_reuse_cue(filtered_db, question):
    history = ['2017年2月SP州，订单支付总额超过100BRL的已送达订单数。']
    assert filtered_execute(filtered_db, question, 'payments', history)[0] == [(1,)]


@pytest.mark.parametrize('question, period', [
    ('截至2018年5月的最近三月商品额', ['2018-03', '2018-06']),
    ('最近三月订单数', ['2018-03', '2018-06']),
    ('2017年2月当月订单数', ['2017-02', '2017-03']),
    ('那 2017 年 2 月呢？', ['2017-02', '2017-03']),
])
def test_month_followup_preserves_explicit_month_and_recent_window(question, period):
    assert m.resolve_scope(question, ['2018年5月订单数'], CAT)['period'] == period


@pytest.mark.parametrize('question', [
    '上个月商品成交额占比呢？', '去年同期的订单数怎么变？', '上个月订单数变多了吗？', '那上个月和本月相比呢？',
])
def test_month_followup_cannot_replace_an_undefined_change_with_a_scalar(question):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(question, ['2017年1月商品成交额'], CAT)



@pytest.mark.parametrize('unit', ['BRL', ' brl', '巴西雷亚尔', '雷亚尔'])
def test_followup_brl_unit_preserves_amount_threshold_across_turns(filtered_db, unit):
    first = '2017年1月SP州，订单支付总额超过100BRL的已送达订单有多少单？'
    second = f'那商品成交额是多少{unit}？'
    assert filtered_execute(filtered_db, second, 'gmv', [first])[0] == [(100,)]
    assert filtered_execute(filtered_db, '那支付客单价呢？', 'aov', [first, second])[0] == [(120,)]


@pytest.mark.parametrize('unit', ['美元', 'USD', 'EUR', '英镑', 'GBP'])
def test_followup_brl_unit_is_not_a_conversion_request(filtered_db, unit):
    first = '2017年1月SP州，订单支付总额超过100BRL的已送达订单有多少单？'
    with pytest.raises(m.MetricPlanError, match='币种|换算|BRL'):
        filtered_execute(filtered_db, f'那商品成交额是多少{unit}？', 'gmv', [first])


def test_followup_brl_unit_shorthand_keeps_only_monetary_request(filtered_db):
    first = '2017年1月SP州，订单支付总额超过100BRL的已送达订单数。'
    assert filtered_execute(filtered_db, '那商品成交额多少 BRL？', 'gmv', [first])[0] == [(100,)]
    with pytest.raises(m.MetricPlanError, match='金额|币种|BRL'):
        filtered_execute(filtered_db, '那订单数是多少BRL？', 'orders', [first])


@pytest.mark.parametrize('followup', ['那支付了多少笔？', '那么，付款了几笔呢？', '那一共支付了多少笔？'])
def test_payment_verb_followup_keeps_voucher_rows(mixed_payment_db, followup):
    first = '2017年1月SP州，使用代金券支付的已送达订单数。'
    mixed_payment_db.execute("INSERT INTO business.delivered_payments VALUES('2017-01','SP','voucher',7,'O2')")
    assert filtered_execute(mixed_payment_db, followup, 'orders', [first])[0] == [(2,)]
    assert filtered_execute(mixed_payment_db, '那支付记录金额合计呢？', 'payments', [first, followup])[0] == [(17,)]


@pytest.mark.parametrize('raw', [
    '{"metrics":["payment_records"],"dimensions":["state"],"top":5,"sort_by":"payment_records"}',
    '{"metrics":["orders"],"dimensions":[]}',
])
def test_payment_record_ranking_preserves_requested_limit_and_dimension(mixed_payment_db, raw):
    mixed_payment_db.executemany(
        'INSERT INTO business.delivered_payments VALUES(?,?,?,?,?)',
        [('2017-01', state, 'boleto', 20, state) for state in ('BA', 'RJ', 'MG', 'MG', 'RS', 'SC')])
    question = '2017年1月，已送达订单中，支付记录笔数最多的5个客户州。'
    scope = m.resolve_scope(question, [], CAT)
    sql = m.compile_plan(m.parse_plan(raw, CAT, scope), scope, CAT)['sql']
    rows = mixed_payment_db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0]).fetchall()
    assert rows == [('SP', 7), ('MG', 2), ('BA', 1), ('RJ', 1), ('RS', 1)]


@pytest.mark.parametrize('suffix', [
    '最多的客户州', '最少的5个客户州', '最多的5个客户州，按支付记录笔数升序', '最多3笔的订单数',
    '最多的5个客户州，按支付方式分组', '最多的5个客户州，按支付金额降序',
])
def test_payment_record_ranking_clarifies_unsupported_scope(suffix):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年1月已送达订单中，支付记录笔数' + suffix, [], CAT)


@pytest.mark.parametrize('group', ['每州', '每个月', '各州内'])
def test_payment_record_ranking_cannot_flatten_each_groups_leaders(group):
    question = f'2017年已送达订单中，{group}支付记录笔数最多的5个支付方式。'
    with pytest.raises(m.MetricPlanError, match='组内|全局'):
        m.resolve_scope(question, [], CAT)


def test_payment_record_ranking_followup_preserves_type_and_changes_grouping(mixed_payment_db):
    first = '2017年1月使用代金券支付的已送达订单数。'
    second = '那支付记录笔数最多的两个客户州呢？'
    mixed_payment_db.executemany('INSERT INTO business.delivered_payments VALUES(?,?,?,?,?)', [
        ('2017-01', state, 'voucher', 20, state) for state in ('BA', 'RJ', 'RJ')])
    rows, _, _ = filtered_execute(mixed_payment_db, second, 'orders', [first])
    assert rows == [('RJ', 2), ('BA', 1)]


def test_payment_record_ranking_is_not_changed_by_showing_another_metric(mixed_payment_db):
    mixed_payment_db.execute("INSERT INTO business.delivered_payments VALUES('2017-01','MG','voucher',900,'O7')")
    question = '2017年1月已送达订单中，支付记录笔数最多的1个客户州，返回支付记录笔数和支付记录金额合计。'
    scope = m.resolve_scope(question, [], CAT)
    raw = '{"metrics":["payment_records","payments"],"dimensions":["state"],"top":1,"sort_by":"payments"}'
    sql = m.compile_plan(m.parse_plan(raw, CAT, scope), scope, CAT)['sql']
    rows = mixed_payment_db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0]).fetchall()
    assert rows == [('SP', 7, 290)]
    with pytest.raises(m.MetricPlanError, match='排名|排序'):
        m.resolve_scope('2017年1月已送达订单中，支付记录笔数和支付记录金额合计最多的1个客户州。', [], CAT)


def test_payment_verb_followup_ambiguous_order_unit(mixed_payment_db):
    first = '2017年1月SP州，使用代金券支付的已送达订单数。'
    with pytest.raises(m.MetricPlanError, match='笔数|订单数'):
        filtered_execute(mixed_payment_db, '那支付了多少笔订单？', 'orders', [first])


def test_followup_counts_distinct_orders_with_matching_non_card_records(mixed_payment_db):
    first = '2017年1月已送达订单中，不使用信用卡的支付记录金额合计。'
    second = '沿用筛选条件，查询订单数。'
    assert filtered_execute(mixed_payment_db, first)[0] == [(110,)]
    rows, sql, _ = filtered_execute(mixed_payment_db, second, history=[first])
    assert rows == [(3,)] and 'COUNT(DISTINCT order_id)' in sql and "payment_type <> 'credit_card'" in sql
    rows, _, _ = filtered_execute(mixed_payment_db, '那支付记录金额合计呢？', history=[first, second])
    assert rows == [(110,)]


def test_followup_sums_only_records_of_orders_without_any_card_payment(mixed_payment_db):
    first = '2017年1月已送达订单中，不使用信用卡的订单数。'
    second = '这些订单的支付记录金额合计是多少？'
    third = '已送达订单，追加单笔支付金额至少65 BRL，查询支付记录金额合计。'
    assert filtered_execute(mixed_payment_db, first)[0] == [(2,)]
    rows, sql, _ = filtered_execute(mixed_payment_db, second, history=[first])
    assert rows == [(80,)] and 'NOT EXISTS' in sql and 'excluded_payment.order_id = delivered_payments.order_id' in sql
    rows, sql, _ = filtered_execute(mixed_payment_db, third, history=[first, second])
    assert rows == [(70,)] and 'NOT EXISTS' in sql and 'payment_record_value_brl >= 65' in sql
    rows, sql, _ = filtered_execute(mixed_payment_db, '不限单笔支付金额，查询已送达订单数。', history=[first, second, third])
    assert rows == [(2,)] and 'NOT EXISTS' in sql


def test_explicit_payment_filter_rebinds_the_grain_and_can_be_cleared(mixed_payment_db):
    first = '2017年1月SP州已送达订单中，不使用信用卡的订单数。'
    second = '时间不变，付款方式不等于信用卡，查询支付记录金额合计。'
    third = '那订单数呢？'
    assert filtered_execute(mixed_payment_db, second, history=[first])[0] == [(110,)]
    assert filtered_execute(mixed_payment_db, third, history=[first, second])[0] == [(3,)]
    rows, sql, _ = filtered_execute(mixed_payment_db, '不限付款方式，查询已送达订单数。', history=[first, second, third])
    assert rows == [(4,)] and 'delivered_payments' not in sql and "customer_state = 'SP'" in sql


def test_inherited_payment_exclusion_requires_a_known_origin():
    first = '2017年1月已送达订单中，排除信用卡，查询商品成交额。'
    with pytest.raises(m.MetricPlanError, match='排除条件.*重新明确'):
        m.resolve_scope('沿用筛选条件，查询支付记录金额合计。', [first], CAT)


def test_elliptical_payment_followup_without_history_needs_a_range():
    with pytest.raises(m.MetricPlanError, match='历史时间范围'):
        m.resolve_scope('那订单数呢？', [], CAT)


@pytest.fixture
def category_db(filtered_db):
    filtered_db.execute('CREATE TABLE business.delivered_items(order_month TEXT,delivery_month TEXT,customer_state TEXT,product_category_name TEXT,item_price_brl REAL)')
    filtered_db.executemany('INSERT INTO business.delivered_items VALUES(?,?,?,?,?)',[
        ('2017-01','2017-02','SP','cama_mesa_banho',70),
        ('2017-01','2017-02','SP',None,30),
        ('2017-01','2017-02','SP','beleza_saude',60),
        ('2017-02','2017-03','RJ','beleza_saude',40),
    ])
    return filtered_db


@pytest.mark.parametrize('selector,expected',[
    ('商品品类为cama_mesa_banho',70),
    ('只看cama_mesa_banho品类',70),
    ('商品品类不等于cama_mesa_banho',90),
    ('排除cama_mesa_banho品类',90),
])
def test_category_predicate_uses_item_grain_and_exclusion_keeps_missing(category_db,selector,expected):
    rows,sql,scope=filtered_execute(category_db,'2017年1月'+selector+'的商品成交额是多少？','payments')
    assert rows==[(expected,)] and 'business.delivered_items' in sql
    assert scope['grouping_override']==[] and 'GROUP BY' not in sql
    assert scope['filters'][0]['field']=='category'
    assert ('IS NULL' in sql)==(expected==90)


def test_category_followup_replaces_inherits_and_clears_only_that_field(category_db):
    first='2017年1月SP州商品品类为cama_mesa_banho的商品成交额是多少？'
    second='时间和地区不变，改查商品品类为beleza_saude的商品成交额。'
    assert filtered_execute(category_db,second,history=[first])[0]==[(60,)]
    third='沿用筛选和时间，查询已售商品件数。'
    assert filtered_execute(category_db,third,history=[first,second])[0]==[(1,)]
    rows,sql,_=filtered_execute(category_db,'时间和地区不变，不限定商品品类，查询商品成交额。',history=[first,second,third])
    assert rows==[(160,)] and "customer_state = 'SP'" in sql and 'product_category_name' not in sql


def test_category_filter_can_keep_explicit_state_groups_and_sort(category_db):
    q='2017年第一季度商品品类为beleza_saude，按客户州汇总商品成交额，按商品成交额降序取前2个州，返回州和商品成交额。'
    rows,sql,scope=filtered_execute(category_db,q)
    assert rows==[('SP',60),('RJ',40)] and scope['grouping_override']==['state']
    assert 'GROUP BY customer_state' in sql


@pytest.mark.parametrize('unit',['单位为pcs','单位：pcs','以pcs为单位'])
def test_item_unit_pcs_is_not_a_category_filter(category_db,unit):
    rows,sql,scope=filtered_execute(category_db,'2017年第一季度已售商品件数合计是多少？'+unit+'。','items')
    assert rows==[(4,)] and not scope.get('filters')
    assert 'product_category_name' not in sql


def test_item_unit_pcs_does_not_narrow_a_category_distribution(category_db):
    rows,sql,scope=filtered_execute(category_db,'2017年第一季度按商品品类统计已售商品件数，单位为pcs。','items')
    assert set(rows)=={(None,1),('beleza_saude',2),('cama_mesa_banho',1)}
    assert scope['grouping_override']==['category'] and not scope.get('filters')


def test_bare_category_code_needs_an_explicit_field_context():
    with pytest.raises(m.MetricPlanError,match='品类|明确'):
        m.resolve_scope('2017年1月beleza_saude的商品成交额是多少？',[],CAT)


def test_category_whitelist_matches_available_profile_and_does_not_change_formulas():
    rule=CAT['filter_fields']['category']
    assert len(rule['values'])==len(set(rule['values']))==73
    assert rule['views']==['items'] and rule['column']=='product_category_name'
    assert CAT['views']['items']['metrics']['gmv']['expression']=='SUM(item_price_brl)'


@pytest.mark.parametrize('selector',[
    '商品品类为health_beauty','商品品类为服装','bed_bath_table品类',
    '商品品类为beleza_saude和perfumaria','不排除beleza_saude品类','商品品类为空',
])
def test_unknown_multiple_or_ambiguous_category_conditions_stop_before_sql(selector):
    with pytest.raises(m.MetricPlanError,match='品类'):
        m.resolve_scope('2017年1月'+selector+'的商品成交额是多少？',[],CAT)


@pytest.mark.parametrize('metric',['订单数','支付总额','支付客单价'])
def test_category_filter_cannot_silently_become_an_order_or_payment_measure(metric):
    with pytest.raises(m.MetricPlanError,match='品类'):
        m.resolve_scope('2017年1月商品品类为beleza_saude的'+metric+'是多少？',[],CAT)


@pytest.mark.parametrize('owner',['卖家位于SP州','按商家所在地区','seller_state=SP','发货地为SP州'])
def test_seller_location_cannot_be_compiled_as_customer_location(owner):
    with pytest.raises(m.MetricPlanError,match='卖家|客户州'):
        m.resolve_scope('2017年1月'+owner+'的商品成交额是多少？',[],CAT)


def test_unconfirmed_seller_filter_is_not_lost_in_a_followup():
    with pytest.raises(m.MetricPlanError,match='上一问'):
        m.resolve_scope('时间不变，查询商品成交额。',['2017年1月卖家位于SP州的商品成交额是多少？'],CAT)


@pytest.mark.parametrize('status',['状态为canceled','状态不为canceled','状态为delivered'])
def test_cancellation_rate_cannot_filter_its_status_denominator(filtered_db,status):
    with pytest.raises(m.MetricPlanError,match='取消率|分母'):
        filtered_execute(filtered_db,'2017年1月'+status+'，订单取消率是多少？','cancel_rate')


def test_compiler_enforces_cancellation_denominator_for_direct_callers():
    scope=m.resolve_scope('2017年1月',[],CAT)
    scope['filters']=[dict(field='order_status',op='eq',value='canceled')]
    with pytest.raises(m.MetricPlanError,match='分母'):
        m.compile_plan(plan(['cancel_rate']),scope,CAT)


def test_payment_order_amount_ambiguity_requires_separate_queries():
    with pytest.raises(m.MetricPlanError,match='金额|单独'):m.resolve_scope('2017年1月使用信用卡的已送达订单数和支付总额分别多少？',[],CAT)


def test_same_amount_or_retains_global_state_and_does_not_duplicate_orders(filtered_db):
    rows,sql,scope=filtered_execute(filtered_db,'2017年第一季度SP州，订单支付总额不少于60BRL或者超过100BRL的已送达订单数是多少？')
    assert rows==[(2,)] and ' OR ' in sql and "customer_state = 'SP'" in sql
    assert len(scope['or_filters'])==2


def test_record_threshold_is_not_an_order_total_threshold(filtered_db):
    rows,sql,_=filtered_execute(filtered_db,'2017年1月已送达订单中，单笔支付金额超过60BRL的支付记录金额合计是多少？')
    assert rows==[(140,)] and 'payment_record_value_brl > 60' in sql and 'business.delivered_payments' in sql


def test_overlapping_record_or_is_one_predicate_not_a_sum_of_branches(filtered_db):
    rows,sql,_=filtered_execute(filtered_db,'2017年1月已送达订单中，单笔支付金额不少于50BRL或者超过60BRL的支付记录金额合计是多少？')
    assert rows==[(190,)] and ' OR ' in sql


def test_or_inheritance_replacement_and_explicit_clear(filtered_db):
    old='2017年1月SP州，订单支付总额超过100BRL或者低于80BRL的已送达订单数是多少？'
    rows,sql,scope=filtered_execute(filtered_db,'沿用金额条件和月份，只看已送达订单数。',history=[old])
    assert rows==[(2,)] and len(scope['or_filters'])==2
    rows,sql,scope=filtered_execute(filtered_db,'时间和地区不变，不限定订单支付总额，查询已送达订单数。',history=[old])
    assert rows==[(2,)] and not scope.get('or_filters') and 'order_payment_total_brl >' not in sql
    rows,sql,scope=filtered_execute(filtered_db,'时间不变，改查订单支付总额超过100BRL的已送达订单数。',history=[old])
    assert rows==[(1,)] and not scope.get('or_filters')


def test_added_amount_bound_keeps_the_previous_bound_in_later_turns(filtered_db):
    first='2017年1月SP州，订单支付总额超过80BRL的已送达订单数。'
    second='沿用时间和筛选条件，再加订单支付总额小于130BRL的已送达订单数。'
    rows,sql,scope=filtered_execute(filtered_db,second,history=[first])
    assert rows==[(1,)] and 'order_payment_total_brl > 80' in sql and 'order_payment_total_brl < 130' in sql
    rows,sql,_=filtered_execute(filtered_db,'时间和筛选条件不变，查询订单数。',history=[first,second])
    assert rows==[(1,)] and 'order_payment_total_brl > 80' in sql and 'order_payment_total_brl < 130' in sql
    assert len([f for f in scope['filters'] if f['field']=='order_status'])==1


def test_added_and_bound_keeps_the_existing_or_group(filtered_db):
    first='2017年1月SP州，（订单支付总额小于60BRL或者超过100BRL）的已送达订单数。'
    second='沿用时间和筛选条件，并且再加订单支付总额小于130BRL的已送达订单数。'
    rows,sql,scope=filtered_execute(filtered_db,second,history=[first])
    assert rows==[(1,)] and len(scope['or_filters'])==2 and ' OR ' in sql
    assert 'order_payment_total_brl < 130' in sql


def test_replacement_removes_all_previous_bounds_and_or_for_that_field(filtered_db):
    history=['2017年1月SP州，（订单支付总额小于60BRL或者超过100BRL）的已送达订单数。',
             '沿用时间和筛选条件，再加订单支付总额小于130BRL的已送达订单数。']
    rows,sql,scope=filtered_execute(filtered_db,'时间和地区不变，改为订单支付总额不超过80BRL的已送达订单数。',history=history)
    assert rows==[(1,)] and not scope.get('or_filters') and ' OR ' not in sql
    assert ' > 100' not in sql and ' < 60' not in sql and ' < 130' not in sql


@pytest.mark.parametrize('clear',['不限州','不限客户州','不限制州','不限制客户州'])
@pytest.mark.parametrize('region',['SP州','排除SP州'])
def test_state_clear_variants_clear_positive_and_negative_filters(filtered_db,clear,region):
    history=['2017年第一季度'+region+'，订单支付总额超过40BRL的已送达订单数。']
    second='时间和其余条件不变，'+clear+'，查询订单数。'
    rows,sql,_=filtered_execute(filtered_db,second,history=history)
    assert rows==[(3,)] and 'customer_state' not in sql and 'order_payment_total_brl > 40' in sql
    assert filtered_execute(filtered_db,'时间和筛选条件不变，查询订单数。',history=history+[second])[0]==[(3,)]


@pytest.mark.parametrize('invalid',[
    '2017年1月商品品类为health_beauty的商品成交额。',
    '2017年1月RJ州使用PayPal支付的金额是多少？',
    '2017年1月ZZ州的商品成交额是多少？',
])
def test_unconfirmed_filter_remains_unconfirmed_across_repeated_followups(invalid):
    history=[invalid]
    for _ in range(3):
        question='时间和地区不变，查询商品成交额。'
        with pytest.raises(m.MetricPlanError,match='上一问|筛选'):
            m.resolve_scope(question,history,CAT)
        history.append(question)
    scope=m.resolve_scope('2017年2月SP州的商品成交额是多少？',history,CAT)
    assert scope['state']=='SP' and scope['period']==['2017-02','2017-03']


@pytest.mark.parametrize('question',[
    '沿用时间和筛选条件，追加订单支付总额小于60BRL或者超过100BRL的已送达订单数。',
    '时间不变，追加并改为订单支付总额小于130BRL的已送达订单数。',
])
def test_undefined_second_or_group_or_mixed_change_requires_clarification(question):
    history=['2017年1月SP州，（订单支付总额小于60BRL或者超过100BRL）的已送达订单数。']
    with pytest.raises(m.MetricPlanError,match='追加|替换|OR'):
        m.resolve_scope(question,history,CAT)


def test_record_or_inherits_with_new_method_and_empty_sum_stays_null(filtered_db):
    old='2017年1月已送达订单中，单笔支付金额低于60BRL或者超过60BRL的支付记录金额合计是多少？'
    rows,sql,scope=filtered_execute(filtered_db,'沿用金额条件和月份，只看信用卡的支付记录金额合计。',history=[old])
    assert rows==[(120,)] and ' OR ' in sql and "payment_type = 'credit_card'" in sql
    assert filtered_execute(filtered_db,'2017年1月已送达订单中单笔支付金额超过999BRL的支付记录金额合计是多少？')[0]==[(None,)]


@pytest.mark.parametrize('q',[
 '2017年1月订单支付总额超过100BRL或者单笔支付金额低于20BRL的已送达订单数',
 '2017年1月订单支付总额超过100BRL且单笔支付金额低于20BRL的已送达支付记录金额合计',
 '2017年1月单笔支付金额超过60BRL的已送达订单数',
 '2017年1月（订单支付总额超过100BRL或低于20BRL的已送达订单数',
 '2017年1月订单支付总额超过100BRL或低于20BRL且客户州为SP的已送达订单数',
 '2017年1月客户州为SP且订单支付总额超过100BRL或低于20BRL的已送达订单数',
 '2017年1月订单支付总额超过100BRL或低于NaN的已送达订单数',
 '2017年1月订单支付总额超过100BRL或低于20万BRL的已送达订单数',
 '2017年1月已送达订单中，单笔支付金额超过60欧元的支付记录金额合计',
 '2017年1月已送达订单中，单笔支付金额超过60 EUR的支付记录金额合计',
 '2017年1月单笔支付金额超过1e3BRL的已送达支付记录金额合计',
 '2017年1月单笔支付金额超过1,000BRL的已送达支付记录金额合计',
 '2017年1月按送达日期统计单笔支付金额超过60BRL的已送达支付记录金额合计',
 '按付款日期统计2017年1月已送达订单中单笔支付金额超过60BRL的支付记录金额合计',
])
def test_incomplete_boolean_and_cross_grain_conditions_stop_before_sql(q):
    with pytest.raises(m.MetricPlanError):m.resolve_scope(q,[],CAT)


def test_or_group_injection_and_enum_or_are_not_accepted():
    scope=m.resolve_scope('2017年1月',[],CAT)
    for group in [
        [{'field':'state','op':'eq','value':'SP'},{'field':'state','op':'eq','value':'RJ'}],
        [{'field':'order_payment_total','op':'gt','value':'1;DROP TABLE orders'},{'field':'order_payment_total','op':'lt','value':'2'}],
        [{'field':'order_payment_total','op':'gt','value':'1'}],
    ]:
        with pytest.raises(m.MetricPlanError):m.compile_plan(plan(['orders']),{**scope,'or_filters':group},CAT)


@pytest.mark.parametrize('question, metric, expected', [
    ('那商品成交额呢？', 'gmv', 100),
    ('那支付客单价呢？', 'aov', 120),
    ('那成交买家去重数呢？', 'buyers', 1),
])
def test_short_metric_switch_retains_order_threshold(filtered_db, question, metric, expected):
    filtered_db.execute("UPDATE business.order_metrics SET delivered_buyer_unique_id='C' WHERE order_payment_total_brl=70")
    first = '2017年1月SP州，订单支付总额超过100 BRL的已送达订单数。'
    assert filtered_execute(filtered_db, question, metric, [first])[0] == [(expected,)]
    assert filtered_execute(filtered_db, '那支付总额呢？', 'payments', [first, question])[0] == [(120,)]


def test_metric_switch_keeps_record_exclusion_even_with_grouping(mixed_payment_db):
    first = '2017年1月SP州，有非信用卡支付记录的已送达订单数。'
    assert filtered_execute(mixed_payment_db, '那单笔支付金额合计呢？', 'payments', [first])[0] == [(110,)]
    rows, _, _ = filtered_execute(mixed_payment_db, '那按支付方式统计支付记录金额呢？', 'payments', [first])
    assert sorted(rows) == [('boleto', 100), ('voucher', 10)]


def test_metric_switch_does_not_relax_cancel_rate_denominator(filtered_db):
    first = '2017年1月SP州，订单支付总额超过100 BRL的已送达订单数。'
    with pytest.raises(m.MetricPlanError, match='分母'):
        filtered_execute(filtered_db, '那订单取消率呢？', 'cancel_rate', [first])
    # A new, self-contained question must not inherit an old threshold.
    assert filtered_execute(filtered_db, '2017年1月SP州商品成交额', 'gmv', [first])[0] == [(160,)]


@pytest.mark.parametrize('question, wrong, expected', [
    ('2017年1月已送达订单数和商品成交额分别是多少？', ['gmv'], [(2, 160)]),
    ('2017年1月按顺序返回商品成交额、支付总额。', ['payments', 'gmv'], [(160, 190)]),
])
def test_two_named_metrics_override_incomplete_or_reversed_plan(filtered_db, question, wrong, expected):
    scope = m.resolve_scope(question, [], CAT)
    parsed = m.parse_plan(json.dumps(dict(metrics=wrong, dimensions=[])), CAT, scope)
    sql = m.compile_plan(parsed, scope, CAT)['sql']
    assert filtered_db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0]).fetchall() == expected


@pytest.mark.parametrize('question, expected', [
    ('2017年1月SP州，已送达订单的支付记录笔数。', 7),
    ('2017年1月SP州，已送达订单中有多少笔信用卡支付记录？', 3),
    ('2017年1月SP州，已送达订单的非信用卡支付记录有多少笔？', 4),
    ('2017年1月SP州，单笔支付金额至少60 BRL的已送达支付记录有多少笔？', 3),
    ('2017年1月SP州，单笔支付金额超过80 BRL的已送达支付记录有多少笔？', 0),
])
def test_payment_row_count_never_counts_distinct_orders(mixed_payment_db, question, expected):
    rows, _, _ = filtered_execute(mixed_payment_db, question, 'orders')
    assert rows == [(expected,)]


@pytest.mark.parametrize('condition, count, amount, orders', [
    ('有非信用卡支付记录', 4, 110, 3),
    ('没有信用卡支付记录', 2, 80, 2),
])
def test_payment_row_count_and_sum_use_same_cohort(mixed_payment_db, condition, count, amount, orders):
    first = f'2017年1月SP州，{condition}的已送达订单数。'
    second = '那支付记录笔数和支付记录金额合计呢？'
    assert filtered_execute(mixed_payment_db, second, 'payments', [first])[0] == [(count, amount)]
    assert filtered_execute(mixed_payment_db, '那订单数呢？', 'orders', [first, second])[0] == [(orders,)]


def test_payment_row_count_origin_keeps_mixed_orders(mixed_payment_db):
    first = '2017年1月已送达订单中，非信用卡支付记录有多少笔？'
    assert filtered_execute(mixed_payment_db, '那订单数呢？', 'orders', [first])[0] == [(3,)]
    assert filtered_execute(mixed_payment_db, '那支付记录金额合计呢？', 'payments', [first])[0] == [(110,)]


def test_payment_row_count_supports_grouping_and_keeps_table_metadata(mixed_payment_db):
    q = '2017年1月，按支付方式统计已送达支付记录笔数。'
    rows, sql, _ = filtered_execute(mixed_payment_db, q, 'payments')
    assert sorted(rows) == [('boleto', 3), ('credit_card', 3), ('voucher', 1)]
    cursor = mixed_payment_db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0])
    table = m.metric_table({'fields': [d[0] for d in cursor.description]}, CAT)
    assert '笔数' in table['columns'][1]['name']


@pytest.mark.parametrize('question', [
    '2017年1月，已送达订单中只用信用卡支付的订单数。',
    '2017年1月，已送达订单中仅使用信用卡的订单数。',
    '2017年1月，已送达订单中只有信用卡支付的订单数。',
    '2017年1月，已送达订单中信用卡支付记录的平均金额。',
    '2017年1月，全部状态的支付记录有多少笔？',
    '2017年1月，按实际送达日期统计已送达支付记录笔数。',
    '2017年1月，已送达信用卡支付记录有多少笔订单？',
])
def test_unsupported_payment_row_count_scope_must_clarify(mixed_payment_db, question):
    with pytest.raises(m.MetricPlanError):
        filtered_execute(mixed_payment_db, question, 'orders')


@pytest.mark.parametrize('bounds', [
    '订单支付总额大于100且订单支付总额不超过100',
    '订单支付总额大于100且订单支付总额低于50',
    '订单支付总额等于50且订单支付总额不等于50.00',
    '（订单支付总额低于60或超过100）且订单支付总额等于80',
])
def test_impossible_amount_range_is_not_reported_as_no_sales(bounds):
    with pytest.raises(m.MetricPlanError, match='金额'):
        m.resolve_scope('2017年1月' + bounds + '的已送达订单数。', [], CAT)


def test_impossible_amount_followup_uses_effective_bounds(filtered_db):
    first = '2017年1月已送达订单中，单笔支付金额大于50 BRL，查询支付记录金额合计。'
    bad = '追加单笔支付金额不超过50 BRL，查询已送达支付记录金额合计。'
    with pytest.raises(m.MetricPlanError, match='金额'):
        filtered_execute(filtered_db, bad, 'payments', [first])
    good = '改为单笔支付金额不超过50 BRL，查询已送达支付记录金额合计。'
    assert filtered_execute(filtered_db, good, 'payments', [first])[0] == [(50,)]


def test_impossible_amount_check_keeps_valid_or_branch_and_singleton(filtered_db):
    question = '2017年1月（订单支付总额低于60或超过100）且订单支付总额等于120的已送达订单数。'
    assert filtered_execute(filtered_db, question)[0] == [(1,)]
    question = '2017年1月订单支付总额至少70且订单支付总额不超过70的已送达订单数。'
    assert filtered_execute(filtered_db, question)[0] == [(1,)]


def test_conflicting_state_exclusion_cannot_invert_the_selected_population(filtered_db):
    first = '2017年1月SP州，已送达订单数。'
    with pytest.raises(m.MetricPlanError, match='地区|州'):
        filtered_execute(filtered_db, '追加排除SP州，查询已送达订单数。', 'delivered_orders', [first])
    with pytest.raises(m.MetricPlanError, match='地区|州'):
        m.resolve_scope('2017年1月SP州，客户州不等于SP的订单数。', [], CAT)
    assert filtered_execute(filtered_db, '改为排除SP州，查询已送达订单数。', 'delivered_orders', [first])[0] == [(0,)]


def test_delivered_subset_cannot_supply_cancellation_denominator(filtered_db):
    with pytest.raises(m.MetricPlanError, match='分母'):
        filtered_execute(filtered_db, '2017年1月已送达订单的订单取消率。', 'cancel_rate')
    # Parallel totals have separate denominators. Do not globally filter to delivered.
    rows, _, _ = filtered_execute(filtered_db, '2017年1月已送达订单数与取消率分别是多少？')
    assert rows == [(2, pytest.approx(100 / 3))]


def test_ambiguous_count_unit_after_payment_scope_needs_clarification(mixed_payment_db):
    first = '2017年1月有非信用卡支付记录的已送达订单数。'
    with pytest.raises(m.MetricPlanError, match='笔数|订单数'):
        filtered_execute(mixed_payment_db, '那有多少笔呢？', 'orders', [first])


@pytest.mark.parametrize('followup, expected', [
    ('那商品成交额是多少？', [(100,)]),
    ('那么，支付客单价是多少呢？', [(120,)]),
    ('那商品成交额和支付总额分别是多少？', [(100, 120)]),
    ('那成交客户数呢？', [(1,)]),
])
def test_amount_filter_survives_natural_metric_question_endings(filtered_db, followup, expected):
    first = '2017年1月SP州，订单支付总额超过100的已送达订单数。'
    assert filtered_execute(filtered_db, followup, 'orders', [first])[0] == expected


@pytest.mark.parametrize('question, expected', [
    ('2017年1月已送达订单中，有几笔支付？', [(7,)]),
    ('2017年1月已送达订单中，支付记录有多少笔，合计金额是多少？', [(7, 290)]),
    ('2017年1月已送达订单中，至少两笔支付记录的订单数是多少？', [(3,)]),
    ('2017年1月已送达订单中有两笔以上支付记录的订单数量，不是分期数。', [(3,)]),
    ('2017年1月支付记录笔数不少于2笔的已送达订单数。', [(3,)]),
])
def test_transaction_count_is_distinct_from_orders_with_multiple_payments(mixed_payment_db, question, expected):
    # O1, O2 and O6 each have at least two payments. O5 has none.
    mixed_payment_db.execute("UPDATE business.order_metrics SET multi_payment_delivered_flag=1 WHERE order_id IN ('O2','O6')")
    assert filtered_execute(mixed_payment_db, question, 'orders')[0] == expected


def test_payment_count_cannot_be_proposed_for_a_money_only_request():
    scope = m.resolve_scope('2017年1月已送达订单中，按支付方式汇总支付金额。', [], CAT)
    with pytest.raises(m.MetricPlanError, match='笔数'):
        m.compile_plan(plan(['payment_records'], ['payment_type']), scope, CAT)


def test_scalar_payment_count_and_sum_keep_empty_result_despite_model_group(mixed_payment_db):
    question = '2017年1月已送达订单中，单笔支付金额超过100 BRL，查询支付记录笔数和支付记录金额合计。'
    scope = m.resolve_scope(question, [], CAT)
    proposal = '{"metrics":["payments"],"dimensions":["payment_type"]}'
    sql = m.compile_plan(m.parse_plan(proposal, CAT, scope), scope, CAT)['sql']
    assert mixed_payment_db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0]).fetchall() == [(0, None)]


def test_scalar_payment_count_and_short_amount_share_previous_filter(mixed_payment_db):
    first = '2017年1月有非信用卡支付记录的已送达订单数。'
    assert filtered_execute(mixed_payment_db, '那支付记录笔数和金额合计呢？', 'orders', [first])[0] == [(4, 110)]


@pytest.mark.parametrize('condition', ['支付记录有两笔', '恰好两笔支付记录', '支付记录笔数为3笔'])
def test_exact_payment_multiplicity_is_not_the_at_least_two_measure(condition):
    with pytest.raises(m.MetricPlanError, match='笔数'):
        m.resolve_scope(f'2017年1月{condition}的已送达订单数。', [], CAT)
