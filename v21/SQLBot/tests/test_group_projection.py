"""Ranking expressions and ordered output columns, verified on local business views."""
import pytest

from test_metric_query import CAT, category_db, db, filtered_db, filtered_execute, m


@pytest.mark.parametrize('month', ['月份', '下单月', '下单月份'])
@pytest.mark.parametrize('items', ['售出商品件数', '已售商品件数', '商品销量'])
def test_month_projection_preserves_metric_order_and_excludes_freight(category_db, month, items):
    question = f'2017年一季度按月汇总，按月份升序列出{month}、不含运费的商品成交额和{items}。'
    rows, _, scope = filtered_execute(category_db, question, 'buyers')
    assert rows == [('2017-01', 160, 3), ('2017-02', 40, 1)]
    assert scope['metric_hints'] == ['gmv', 'items']


@pytest.mark.parametrize('prefix', ['哪一种付款方式', '哪1个支付方式', '哪1种支付方式'])
def test_payment_rank_count_before_dimension_uses_records_not_value(filtered_db, prefix):
    filtered_db.execute("INSERT INTO business.delivered_payments VALUES ('2017-01','SP','voucher',500)")
    q = f'2017年1月已送达订单中，{prefix}的付款笔数最多？按笔数降序列支付方式、付款笔数与支付金额合计，每笔付款记录计一笔。'
    rows, _, _ = filtered_execute(filtered_db, q, 'payments')
    assert rows == [('credit_card', 2, 120)]


def test_prefix_rank_and_projection_are_independent(category_db):
    q = '2017年第一季度，哪两个客户州的商品成交额最高？列出客户州、已售商品件数、商品成交额。'
    assert filtered_execute(category_db, q, 'orders')[0] == [('SP', 3, 160), ('RJ', 1, 40)]


@pytest.mark.parametrize('bad', [
    '按实际送达月份升序列出下单月、商品成交额',
    '按月份升序列出下单月、含运费的商品成交额',
    '按月份升序列出下单月、已售商品件数、商品销量',
    '按月份升序列出下单月、售出商品件数、未知指标',
    '哪两个客户州的商品成交额最高？按商品成交额升序',
    '哪两个客户州的商品成交额最高？按已售商品件数降序',
    '哪两个客户州的商品成交额最高？按商品成交额降序列支付方式和商品成交额',
    '哪两个客户州的商品成交额最高？按商品成交额降序列客户州、商品成交额、其他金额',
    '哪两个客户州的商品成交额最高？按商品成交额降序列客户州、商品成交额，附加一列',
    '哪几个客户州的商品成交额最高？',
    '哪两个客户州的商品成交额最高？取前3名',
])
def test_ambiguous_or_conflicting_projection_is_not_silently_shortened(bad):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年第一季度，' + bad, [], CAT)


def test_unit_alias_ranks_by_units_and_not_revenue(category_db):
    category_db.execute("INSERT INTO business.delivered_items VALUES ('2017-01','2017-02','RJ','other',900)")
    q = '2017年第一季度，哪一个商品品类的商品销量最高？列出商品品类、商品成交额和商品销量。'
    rows, _, _ = filtered_execute(category_db, q, 'gmv')
    assert rows == [('beleza_saude', 100, 2)]
