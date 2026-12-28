"""Follow-up scope, amount bounds and explicit global ranks on existing SQLite fixtures."""
import json

import pytest

from test_metric_query import CAT, db, filtered_db, filtered_execute, m


@pytest.mark.parametrize('metric', ['商品成交额合计多少BRL', 'GMV合计是多少雷亚尔', '商品成交额合计'])
def test_switching_to_money_preserves_prior_threshold_after_month_change(filtered_db, metric):
    previous = ['2017年2月SP州已送达订单中，订单支付总额高于100BRL的有多少单？', '那上个月呢？']
    rows, sql, scope = filtered_execute(filtered_db, '那' + metric + '？', 'gmv', previous)
    assert rows == [(100,)]  # The second SP order paid 70. Without the threshold the total is 160.
    assert 'order_payment_total_brl > 100' in sql and "order_status = 'delivered'" in sql
    assert scope['period'] == ['2017-01', '2017-02'] and scope['state'] == 'SP'


def test_new_explicit_month_does_not_reuse_old_predicate(filtered_db):
    old = ['2017年2月SP州已送达订单中，订单支付总额高于100BRL的有多少单？']
    rows, sql, _ = filtered_execute(filtered_db, '2017年1月SP州商品成交额合计多少BRL？', 'gmv', old)
    assert rows == [(160,)] and 'order_payment_total_brl' not in sql


@pytest.mark.parametrize('first,move', [('2017年2月', '再往前一个月'), ('2016年12月', '再往后一个月')])
def test_relative_month_ignores_model_supplied_extra_metrics(first, move):
    history = ['按实际送达日期统计，' + first + 'SP州的已送达订单有多少单？']
    scope = m.resolve_scope(move + '呢？', history, CAT)
    noisy = dict(metrics=['gmv', 'delivered_orders', 'orders'], dimensions=['month'], top=3, sort_by='gmv')
    plan = m.parse_plan(json.dumps(noisy), CAT, scope)
    assert plan['metrics'] == ['delivered_orders'] and plan['dimensions'] == []
    assert plan['top'] is None and plan['sort_by'] is None
    assert scope['period'] == ['2017-01', '2017-02'] and scope['date_basis'] == 'delivery'
    assert scope['state'] == 'SP'


def test_relative_month_does_not_guess_between_two_metrics():
    with pytest.raises(m.MetricPlanError, match='一个明确的汇总指标'):
        m.resolve_scope('再往前一个月呢？', ['2017年2月订单数和商品成交额'], CAT)


@pytest.mark.parametrize('old_limit', ['超过120', '高于150'])
def test_added_inclusive_ceiling_explains_conflict(old_limit):
    history = ['2017年1月已送达订单中订单支付总额' + old_limit + 'BRL的有多少单？']
    with pytest.raises(m.MetricPlanError, match='区间互斥.*上下限'):
        m.resolve_scope('再加一条，订单支付总额不能超过120 BRL，还有多少单？', history, CAT)


def test_equal_inclusive_endpoints_are_possible(filtered_db):
    history = ['2017年1月已送达订单中订单支付总额不低于120 BRL的有多少单？']
    rows, sql, _ = filtered_execute(filtered_db, '追加订单支付总额不能超过120 BRL，还有多少单？',
                                    'gmv', history)
    assert rows == [(1,)] and '>= 120' in sql and '<= 120' in sql


@pytest.mark.parametrize('history', [[], ['2017年1月全部状态订单数'], ['2017年1月状态为canceled的订单数']])
def test_added_amount_needs_confirmed_delivery(history):
    with pytest.raises(m.MetricPlanError, match='已送达'):
        m.resolve_scope('新增订单支付总额不能超过90BRL，还有多少单？', history, CAT)


def test_replay_of_added_ceiling_still_constrains_next_question(filtered_db):
    history = ['2017年1月SP州已送达订单中订单支付总额超过60BRL的订单数',
               '追加订单支付总额不能超过90BRL，还有多少单？']
    rows, sql, _ = filtered_execute(filtered_db, '那商品成交额合计多少BRL？', 'orders', history)
    assert rows == [(60,)] and '> 60' in sql and '<= 90' in sql


@pytest.mark.parametrize('suffix', ['？取前2名', '，列出前二名'])
def test_named_dimension_uses_leading_metric_even_with_extra_return_columns(filtered_db, suffix):
    # Existing SP payments are 50, 70, 70. Ranking by sum would instead select MG then RJ.
    filtered_db.executemany("INSERT INTO business.delivered_payments VALUES ('2017-01',?,'boleto',?)",
                            [('RJ', 250), ('RJ', 250), ('MG', 990)])
    question = ('2017年1月已送达订单里，哪些客户州的支付记录笔数最多' + suffix +
                '，依次列出客户州、支付记录笔数和支付记录金额合计。')
    rows, sql, _ = filtered_execute(filtered_db, question, 'orders')
    assert rows == [('SP', 3, 190), ('RJ', 2, 500)]
    assert 'GROUP BY customer_state' in sql and 'ORDER BY payment_records DESC' in sql and 'LIMIT 2' in sql


@pytest.mark.parametrize('text', [
    '哪些客户州的订单数最多？', '哪些客户州的订单数最多？取前0名',
    '哪些客户州的订单数和商品成交额最高？取前3名',
    '已送达订单中最多3笔支付记录的订单数', '每个客户州的订单数最多，取前3名',
])
def test_global_rank_does_not_infer_unknown_limit_measure_or_per_group_rank(text):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年1月' + text, [], CAT)
