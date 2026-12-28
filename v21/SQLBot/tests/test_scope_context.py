"""A measure becomes an order population only with an unambiguous reference."""
import pytest

from test_metric_query import CAT, db, filtered_db, filtered_execute, m


@pytest.mark.parametrize('reference', ['上述订单', '这批订单', '刚才的订单', '这些订单'])
def test_delivered_count_supplies_referenced_population_only(filtered_db, reference):
    history = ['2017年1月SP州已送达的订单量是多少？']
    q = f'{reference}里，订单支付总额大于85 BRL的商品成交额是多少？'
    rows, sql, scope = filtered_execute(filtered_db, q, 'payments', history)
    assert rows == [(100,)] and scope['state'] == 'SP' and 'order_payment_total_brl > 85' in sql
    assert filtered_execute(filtered_db, '那支付总额呢？', 'orders', history + [q])[0] == [(120,)]


def test_confirmed_month_and_state_change_keep_the_referenced_population(filtered_db):
    history = ['2017年2月RJ州已送达订单数', '那上个月SP州呢？']
    q = '上述订单中，整单支付总额小于100雷亚尔的卖出了多少件？'
    rows, _, scope = filtered_execute(filtered_db, q, 'orders', history)
    assert rows == [(1,)] and scope['period'] == ['2017-01', '2017-02'] and scope['state'] == 'SP'


@pytest.mark.parametrize('old', [
    '', '所有状态的订单数', '排除已送达订单的订单数', '已取消订单数',
    '已送达订单数和取消率', '订单数和已送达订单数', '按各州统计已送达订单数',
    '已送达订单数，后面再查退款', '全部状态的已送达订单数',
])
def test_no_invented_population_from_unconfirmed_or_mixed_measure(old):
    history = ['2017年1月' + old] if old else []
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('这批订单里，订单支付总额高于90BRL的卖出了多少件？', history, CAT)


@pytest.mark.parametrize('question', [
    '订单支付总额超过70BRL的商品成交额？',
    '这些订单不限订单状态，订单支付总额高于50BRL的有多少单？',
    '上述订单的取消率是多少？',
])
def test_delivered_measure_not_a_general_status_filter(question):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(question, ['2017年1月已送达订单数'], CAT)


@pytest.mark.parametrize('switch', ['改看', '改为', '换成'])
def test_payment_replacement_keeps_other_predicates_with_no_duplicate_filter(filtered_db, switch):
    first = '2017年1月SP州已送达订单中，单笔支付金额大于60 BRL的boleto支付记录有多少笔？'
    q = switch + '信用卡，支付笔数和支付金额合计是多少？'
    rows, _, scope = filtered_execute(filtered_db, q, 'orders', [first])
    assert rows == [(1, 70)] and scope['state'] == 'SP'
    assert [f['value'] for f in scope['filters'] if f['field'] == 'payment_type'] == ['credit_card']
    assert filtered_execute(filtered_db, '那支付记录金额合计呢？', 'orders', [first, q])[0] == [(70,)]


@pytest.mark.parametrize('history', [[], ['2017年1月SP州的信用卡支付金额'],
    ['2017年1月SP州已送达订单的信用卡支付笔数', '2017年2月所有状态订单量'],
    ['2017年1月订单状态为canceled的订单量']])
def test_replacement_does_not_create_a_delivered_scope(history):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('改看代金券，支付记录笔数是多少？', history, CAT)
