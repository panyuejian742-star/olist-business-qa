"""Check the per-order payment count against the mixed-grain SQLite fixture."""

import pytest

from test_metric_query import CAT, db, filtered_db, filtered_execute, m, mixed_payment_db


@pytest.mark.parametrize('phrase', [
    '有两笔或更多支付记录的已送达订单数',
    '支付记录有 2 笔或更多的已送达订单数量',
    '已送达订单中，有多笔支付记录的订单量',
    '多笔支付已送达订单数',
    '有多少已送达订单有至少两笔支付记录',
    '已送达订单中，有多少单有两笔以上支付记录',
    '有 2 笔或者更多支付记录的已送达订单有多少',
    '已送达订单中有多笔付款记录的订单数，不是分期数',
    '已送达且有两笔或更多支付记录的订单共有几单',
    '多笔支付记录的已送达订单数（并非分期数）',
    '有多少张已送达订单实际用了两笔以上支付记录',
    '有几个已送达订单使用了2笔或更多付款记录',
    '订单状态为delivered，有多笔支付记录的订单数',
])
def test_orders_with_several_payments_count_once(mixed_payment_db, phrase):
    # Seven payments in three orders (3 + 2 + 2), plus a delivered order without payments.
    mixed_payment_db.execute(
        "UPDATE business.order_metrics SET multi_payment_delivered_flag=1 WHERE order_id IN ('O2','O6')"
    )
    rows, sql, _ = filtered_execute(mixed_payment_db, '2017年1月，' + phrase + '？', 'orders')
    assert rows == [(3,)]
    assert 'multi_payment_delivered_flag' in sql and 'JOIN' not in sql


def test_order_total_still_limits_multi_payment_orders(mixed_payment_db):
    mixed_payment_db.execute(
        "UPDATE business.order_metrics SET multi_payment_delivered_flag=1 WHERE order_id IN ('O2','O6')"
    )
    question = '2017年1月，订单支付总额超过75且有两笔或更多支付记录的已送达订单数？'
    rows, sql, _ = filtered_execute(mixed_payment_db, question, 'payments')
    assert rows == [(1,)]
    assert 'order_payment_total_brl > 75' in sql and 'multi_payment_delivered_flag' in sql


@pytest.mark.parametrize('phrase', [
    '恰好2笔支付记录的已送达订单数',
    '有12笔或更多支付记录的已送达订单数',
    '有三笔以上支付记录的已送达订单数',
    '有两笔或三笔支付记录的已送达订单数',
    '没有多笔支付记录的已送达订单数',
    '排除多笔支付记录的已送达订单数',
    '未有多笔支付记录的已送达订单数',
    '不包含多笔支付记录的已送达订单数',
    '不满足至少两笔支付记录的已送达订单数',
    '仅有多笔支付记录的已送达订单数',
    '有多少张已送达订单实际用了恰好两笔支付记录',
    '有多少张已送达订单实际用了两笔或三笔支付记录',
    '有多少张已送达订单实际用了两笔或更多支付记录或订单支付总额超过50',
    '有多少张已送达订单实际用了两笔或更多分期付款',
    '有多少张订单实际用了两笔或更多支付记录',
    '有多笔支付记录的订单数，订单状态不是已送达',
    '有两笔以内支付记录的已送达订单数',
    '至多两笔支付记录的已送达订单数',
    '支付记录不多于两笔的已送达订单数',
    '有两笔或更少支付记录的已送达订单数',
    '不足两笔或更多支付记录的已送达订单数',
    '有多少已送达订单有多笔支付方式',
    '有多少已送达订单有两笔或更多支付记录金额',
    '已送达订单中有多少单有多笔支付记录的笔数',
    '订单支付总额不少于2笔支付记录的已送达订单数',
    '全部状态有多笔支付记录的订单数',
    '有多笔分期付款的已送达订单数',
    '有两笔或更多支付记录的已送达订单数，分期数不少于2',
    '有两笔或更多支付记录的已送达订单数和订单支付总额',
    '有两笔或更多支付记录的已送达订单支付总额',
    '有多笔支付记录的已送达订单的成交客户数',
    '有多笔支付记录的已送达订单的分期数',
    '有多笔支付记录的已送达订单的支付记录笔数',
    '有至少两笔支付记录的已送达订单有多少笔',
    '有两笔或更多支付记录的全部状态订单数',
    '有两笔或更多支付记录或订单支付总额超过90的已送达订单数',
    '订单支付总额低于90或者有两笔或更多支付记录的已送达订单数',
    '支付记录笔数为2笔或更多且订单总额较高的已送达订单数',
])
def test_unresolved_payment_count_does_not_fall_back_to_order_count(phrase):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2018年3月，' + phrase + '？', [], CAT)


@pytest.mark.parametrize('phrase', [
    '平均每单付了多少钱',
    '每单平均支付金额',
    '平均每个订单实际支付了多少',
    '每张订单平均实付多少钱',
    '每单实付金额的平均值',
    '订单支付总额大于10的订单，每单平均支付了多少',
])
def test_average_per_order_overrides_total_proposal(filtered_db, phrase):
    rows, sql, _ = filtered_execute(filtered_db, '2017年1月，SP州已送达订单' + phrase + '？', 'payments')
    assert rows == [(95,)]  # (120 + 70) / 2, not the sum or the mean over three payments.
    assert 'AVG(order_payment_total_brl)' in sql


@pytest.mark.parametrize('phrase', [
    '平均每笔实际支付金额',
    '每笔平均付了多少钱',
    '单笔支付金额的平均值',
    '支付记录的平均金额',
    '每条支付记录平均支付了多少',
])
def test_unavailable_record_average_cannot_be_order_average(phrase):
    with pytest.raises(m.MetricPlanError, match='单笔'):
        m.resolve_scope('2017年1月已送达订单' + phrase, [], CAT)


@pytest.mark.parametrize('phrase', ['平均每单付了多少笔', '每单平均支付了多少次', '每个订单平均支付笔数'])
def test_average_payment_frequency_is_not_money(phrase):
    with pytest.raises(m.MetricPlanError, match='笔数'):
        m.resolve_scope('2017年1月已送达订单' + phrase, [], CAT)


def test_order_average_and_total_remain_separate(filtered_db):
    rows, _, _ = filtered_execute(filtered_db, '2017年1月已送达订单的每单平均支付金额和支付总额。', 'payments')
    assert rows == [(95, 190)]
    rows, _, _ = filtered_execute(filtered_db, '2017年1月，不要每单平均支付金额，只返回支付总额。', 'aov')
    assert rows == [(190,)]


@pytest.mark.parametrize('phrase', [
    '退给买家的钱有多少',
    '已经退给了顾客的金额',
    '商家退还了多少货款',
    '实际退还给客户的货款合计',
    '退回的款项总额',
    '商家返还给消费者多少钱',
    '实际退了多少钱',
    '支付总额扣除退回金额后还剩多少',
])
def test_refund_paraphrases_are_rejected_before_planning(phrase):
    assert m.policy_refusal('2017年8月，' + phrase + '？', CAT) == CAT['unavailable']['refund']['message']


@pytest.mark.parametrize('phrase', ['返回买家的支付总额', '返回已送达订单的支付客单价', '订单取消率'])
def test_returning_result_columns_is_not_refunding(phrase):
    assert m.policy_refusal('2017年8月，' + phrase, CAT) is None
