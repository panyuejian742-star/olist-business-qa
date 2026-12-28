"""Check row counts, distinct orders, item counts and output column order."""

import pytest

from test_metric_query import CAT, category_db, db, filtered_db, filtered_execute, m, mixed_payment_db


@pytest.mark.parametrize('wording', ['支付一共有多少笔', '付款总共几笔', '支付记录共计有多少笔'])
def test_method_payment_frequency_counts_rows(mixed_payment_db, wording):
    query = '2017年1月，已送达订单中，信用卡' + wording + '？'
    rows, sql, _ = filtered_execute(mixed_payment_db, query, 'delivered_orders')
    assert rows == [(3,)]  # Two card records on O1, one on O6.
    assert 'COUNT(*)' in sql and 'DISTINCT' not in sql


@pytest.mark.parametrize('wording', ['那有多少个不同的订单用过信用卡？', '那么，几张不同订单使用过信用卡呢？'])
def test_followup_switches_to_distinct_orders_for_the_same_method(mixed_payment_db, wording):
    first = '2017年1月，已送达订单中，信用卡支付一共有多少笔？'
    rows, sql, scope = filtered_execute(mixed_payment_db, wording, 'payments', [first])
    assert rows == [(2,)] and scope['payment_count_scope'] == 'delivered'
    assert 'COUNT(DISTINCT order_id)' in sql and "payment_type = 'credit_card'" in sql


def test_distinct_order_followup_does_not_invent_delivered_scope():
    with pytest.raises(m.MetricPlanError, match='已送达'):
        m.resolve_scope('那有多少个不同的订单用过信用卡？', ['2017年1月，全部状态订单数。'], CAT)


@pytest.mark.parametrize('phrase', [
    '信用卡支付一共有多少笔订单',
    '有多少个不同的订单没用过信用卡',
    '有多少个不同的订单仅用过信用卡',
    '有多少个不同的订单不一定使用过信用卡',
    '信用卡支付记录，笔数和未知费用分别是多少',
    '信用卡支付记录，笔数为2笔',
    '信用卡支付记录，笔数为2笔的订单数',
])
def test_incomplete_or_ambiguous_payment_predicates_still_require_clarification(phrase):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年1月，已送达订单里，' + phrase + '？', [], CAT)


@pytest.mark.parametrize('outputs,expected', [
    ('卖出了多少件商品，商品成交额是多少', (2, 140)),
    ('商品成交额是多少，售出几件商品', (140, 2)),
])
def test_items_and_amount_preserve_both_columns(category_db, outputs, expected):
    category_db.execute("INSERT INTO business.delivered_items VALUES('2017-01','2017-02','SP','cama_mesa_banho',70)")
    query = '2017年1月下单的已送达订单中，只看cama_mesa_banho品类，' + outputs + '？'
    rows, _, _ = filtered_execute(category_db, query, 'gmv')
    assert rows == [expected]


def test_units_sold_alone_are_not_sales_revenue(category_db):
    rows, _, _ = filtered_execute(category_db, '2017年1月，已送达订单卖出了多少件商品？', 'gmv')
    assert rows == [(3,)]


@pytest.mark.parametrize('phrase', ['每单平均卖出了多少件商品', '未售出几件商品'])
def test_unit_count_does_not_silently_replace_average_or_unsold_stock(phrase):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年1月，只看cama_mesa_banho品类，' + phrase, [], CAT)


@pytest.mark.parametrize('outputs,expected', [
    ('笔数和金额合计', (2, 95)),
    ('合计金额与笔数', (95, 2)),
    ('总笔数、合计金额', (2, 95)),
])
def test_detached_payment_columns_share_record_filters(mixed_payment_db, outputs, expected):
    query = '2017年1月，已送达订单中，只看单笔支付金额超过20 BRL的非信用卡支付记录，' + outputs + '分别是多少？'
    rows, sql, _ = filtered_execute(mixed_payment_db, query, 'payments')
    assert rows == [expected]
    assert 'payment_record_value_brl > 20' in sql and "payment_type <> 'credit_card'" in sql
