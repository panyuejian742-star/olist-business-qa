"""Exercise explicit output columns and replayed predicates on small business views."""
import pytest

from test_metric_query import CAT, category_db, db, filtered_db, filtered_execute, m


@pytest.mark.parametrize('buyers', ['多少位不同的成交买家', '几名成交客户', '成交买家有多少人'])
def test_distinct_buyers_are_a_second_measure_on_the_same_orders(filtered_db, buyers):
    question = f'2017年1月SP州已送达的订单里，整单支付总额超过50 BRL的有多少单？对应{buyers}？'
    rows, _, _ = filtered_execute(filtered_db, question, 'orders')
    assert rows == [(2, 1)]  # Two orders from A, not two buyers.


def test_same_year_buyer_count_uses_last_resolved_year_and_amount(filtered_db):
    filtered_db.execute("UPDATE business.order_metrics SET delivered_buyer_unique_id='B' WHERE order_payment_total_brl=70")
    history = ['2018年1月SP州已送达订单中，订单支付总额超过90 BRL的有多少单？', '上个月呢？']
    rows, _, scope = filtered_execute(filtered_db, '那同年1月的成交买家有多少人？', 'payments', history)
    assert rows == [(1,)] and scope['period'] == ['2017-01', '2017-02']
    assert scope['state'] == 'SP'


def test_buyers_as_subject_do_not_override_an_order_count(filtered_db):
    question = '2017年1月SP州，订单支付总额超过50 BRL的已送达订单中，成交买家有多少个订单？'
    assert filtered_execute(filtered_db, question, 'buyers')[0] == [(2,)]


@pytest.mark.parametrize('tail', ['成交买家有多少人和订单数', '多少位买家', '成交客户有多少笔'])
def test_same_year_switch_still_requires_one_explicit_measure(tail):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('同年2月的' + tail + '？', ['2017年1月SP州订单数'], CAT)


@pytest.mark.parametrize('wording', ['实际支付了两笔及以上', '付款2笔以上', '支付记录有两笔或更多'])
def test_prior_year_replays_the_per_order_payment_threshold(filtered_db, wording):
    history = [f'2018年1月SP州已送达订单里，{wording}的有多少单？']
    rows, _, scope = filtered_execute(filtered_db, '去年同期呢？', 'orders', history)
    assert rows == [(1,)]  # Only one of the two SP orders used multiple payments.
    assert scope['state'] == 'SP' and scope['period'] == ['2017-01', '2017-02']


@pytest.mark.parametrize('wording', [
    '恰好支付了两笔', '支付了三笔及以上', '支付了两笔及以下', '没有支付过两笔及以上',
])
def test_other_payment_counts_are_not_a_two_or_more_order_total(wording):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(f'2017年1月已送达订单里，{wording}的有多少单？', [], CAT)


@pytest.mark.parametrize('status', ['全部状态', ''])
def test_month_switch_does_not_invent_delivered_status_for_multiple_payments(status):
    history = [f'2018年1月SP州{status}订单里，实际支付了两笔及以上的有多少单？']
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('去年同期呢？', history, CAT)


@pytest.mark.parametrize('clear', ['把单笔金额限制去掉', '将单笔支付金额条件移除'])
def test_removing_a_record_bound_retains_state_delivery_and_payment_method(filtered_db, clear):
    filtered_db.execute("INSERT INTO business.delivered_payments VALUES ('2017-01','RJ','credit_card',80)")
    first = '2017年1月SP州下单且已送达的订单，信用卡单笔支付金额高于60 BRL的支付记录有多少笔？'
    followup = clear + '，信用卡支付记录的笔数和金额合计各是多少？'
    rows, _, scope = filtered_execute(filtered_db, followup, 'payments', [first])
    assert rows == [(2, 120)] and scope['payment_count_scope'] == 'delivered'
    assert filtered_execute(filtered_db, '那支付记录笔数呢？', 'orders', [first, followup])[0] == [(2,)]


@pytest.mark.parametrize('clear', ['不要把单笔金额限制去掉', '把金额限制去掉', '把单笔金额和支付方式限制去掉'])
def test_ambiguous_removal_does_not_discard_filters(clear):
    history = ['2017年1月SP州已送达订单，信用卡单笔支付金额高于60 BRL的支付记录有多少笔？']
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(clear + '，查询支付记录金额合计。', history, CAT)


def test_cancellation_denominator_is_checked_before_requesting_a_plan(filtered_db):
    history = ['2017年1月SP州已送达订单里，订单支付总额大于90 BRL的有多少单？']
    with pytest.raises(m.MetricPlanError, match='取消率.*分母'):
        m.resolve_scope('这批订单的取消率呢？', history, CAT)
    rows, _, _ = filtered_execute(filtered_db, '不限订单支付总额，不限订单状态，查询取消率。', 'cancel_rate', history)
    assert rows == [(0,)]


def test_referenced_delivered_orders_are_a_subset_even_without_amount_filters(filtered_db):
    history = ['2017年1月已送达订单有多少单？', '那下个月呢？']
    with pytest.raises(m.MetricPlanError, match='分母'):
        m.resolve_scope('查询上述订单的取消率。', history, CAT)
    # A self-contained new question must still be allowed to use all statuses.
    rows, _, _ = filtered_execute(filtered_db, '2017年1月订单取消率是多少？', 'orders', history)
    assert rows == [(pytest.approx(100 / 3),)]


@pytest.mark.parametrize('directive', ['依次列出', '按顺序列出', '列出'])
def test_rank_metric_does_not_reorder_requested_columns(category_db, directive):
    category_db.executemany(
        "INSERT INTO business.delivered_items VALUES ('2017-01','2017-02',?,'beleza_saude',?)",
        [('MG', 110), ('RJ', 5), ('RJ', 5)])
    question = ('2017年第一季度，只看beleza_saude品类，按商品成交额从高到低取前2个客户州，'
                + directive + '客户州、已售商品件数、商品成交额。')
    rows, _, _ = filtered_execute(category_db, question, 'gmv')
    assert rows == [('MG', 1, 110), ('SP', 1, 60)]  # RJ leads on units, but has only 50 BRL.


def test_named_rank_target_can_precede_the_metric_list(category_db):
    q = '2017年1月按商品成交额降序取前1个客户州，列出已售商品件数和商品成交额。'
    assert filtered_execute(category_db, q, 'gmv')[0] == [('SP', 3, 160)]


def test_bare_list_cannot_drop_an_unknown_first_metric():
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年按商品成交额降序取前5个客户州，列出未知指标、商品成交额。', [], CAT)


def test_descriptive_grouping_is_not_a_literal_column_name(filtered_db):
    q = '2017年1月SP州已送达订单按支付方式拆开，列出每种支付方式的支付记录笔数、支付金额合计，按支付金额降序。'
    assert filtered_execute(filtered_db, q, 'orders')[0] == [('credit_card', 2, 120), ('boleto', 1, 70)]


@pytest.mark.parametrize('question, metric, expected', [
    ('按实际送达日期看，2017年第一季度各月的已送达订单数是多少？按送达月份从早到晚列出来。',
     'delivered_orders', [('2017-02', 2), ('2017-03', 1)]),
    ('把2017年上半年的支付总额按下单月份列出来，月份从早到晚。',
     'payments', [('2017-01', 190), ('2017-02', 50)]),
])
def test_listing_monthly_results_does_not_introduce_new_columns(filtered_db, question, metric, expected):
    assert filtered_execute(filtered_db, question, metric)[0] == expected


@pytest.mark.parametrize('columns', ['客户州、已售商品件数', '月份、商品成交额', '客户州、未知指标、商品成交额'])
def test_rank_target_and_metric_must_agree_with_the_output_list(columns):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年按商品成交额降序取前5个客户州，依次列出' + columns + '。', [], CAT)


@pytest.mark.parametrize('question, reason', [
    ('按付款方式分组统计商品成交额', '支付方式.*商品'),
    ('已售商品件数按支付方式汇总', '支付方式.*商品'),
    ('列出订单量最高的5家商家', '卖家|商家'),
    ('哪两家卖家的订单量最多', '卖家'),
    ('已取消的订单按时交付率是多少', '已送达.*准时|准时.*已送达'),
    ('状态为canceled，查询准时送达率', '已送达.*准时|准时.*已送达'),
])
def test_unsupported_measures_are_explained_before_planning(question, reason):
    with pytest.raises(m.MetricPlanError, match=reason):
        m.resolve_scope('2017年1月，' + question, [], CAT)


def test_delivered_on_time_rate_still_uses_only_eligible_orders(filtered_db):
    q = '2017年1月订单状态为已送达，按时送达率是多少？'
    assert filtered_execute(filtered_db, q, 'payments')[0] == [(50,)]


def test_buyer_ranking_projects_amount_first(filtered_db):
    q = '2017年第一季度，成交客户人数最多的前两个客户州，按顺序给出客户州、支付总额和去重成交客户数。'
    assert filtered_execute(filtered_db, q, 'orders')[0] == [('RJ', 50, 1), ('SP', 190, 1)]


def test_explicit_order_and_given_columns_are_independent(category_db):
    q = '2017年1月按已售商品件数降序取前2个客户州，依次给出客户州、商品成交额、已售商品件数。'
    assert filtered_execute(category_db, q, 'items')[0] == [('SP', 160, 3)]


def test_trailing_display_verb_does_not_override_monthly_item_outputs(category_db):
    q = '2017年第一季度，beleza_saude品类每月卖了多少件，商品成交额是多少？按月份升序列出。'
    assert filtered_execute(category_db, q, 'gmv')[0] == [('2017-01', 1, 60), ('2017-02', 1, 40)]


def test_question_form_month_rank_keeps_amount_and_count(filtered_db):
    filtered_db.execute("INSERT INTO business.delivered_payments VALUES ('2017-02','RJ','credit_card',800)")
    q = '2017年一季度已送达订单，支付记录笔数最多的是哪一个月？按笔数降序，列出月份、支付记录笔数和支付金额合计。'
    assert filtered_execute(filtered_db, q, 'payments')[0] == [('2017-01', 3, 190)]


@pytest.mark.parametrize('keep', ['', '沿用原来的金额限制，', '还是原来的金额门槛，'])
def test_clearing_region_keeps_order_amount_for_multi_payment_counts(filtered_db, keep):
    history = ['2017年1月RJ州已送达订单，订单支付总额超过110 BRL的订单量']
    q = '客户州不限了，' + keep + '有多笔付款记录的已送达订单有几单？'
    rows, sql, _ = filtered_execute(filtered_db, q, 'gmv', history)
    assert rows == [(1,)] and 'order_payment_total_brl > 110' in sql


def test_amount_reference_needs_an_existing_threshold():
    with pytest.raises(m.MetricPlanError, match='金额'):
        m.resolve_scope('沿用原来的金额门槛，查询商品成交额。', ['2017年1月SP州已送达订单数。'], CAT)


def test_removing_order_bound_keeps_state_for_sold_units(category_db):
    history = ['2017年第一季度SP州已送达订单里，整单支付总额大于90的订单有多少单？']
    q = '移除整单金额筛选后，卖了多少件商品？'
    assert filtered_execute(category_db, q, 'payments', history)[0] == [(3,)]


def test_new_record_threshold_on_relative_month_uses_confirmed_status(filtered_db):
    history = ['2017年2月SP州已送达订单的信用卡支付记录有多少笔？']
    q = '那上个月呢？只统计单笔支付金额高于55 BRL的信用卡支付记录，总共有几笔？'
    assert filtered_execute(filtered_db, q, 'payments', history)[0] == [(1,)]
    for old in [[], ['2017年2月全部状态订单数'], ['2017年2月已取消订单数']]:
        with pytest.raises(m.MetricPlanError):
            m.resolve_scope(q, old, CAT)


@pytest.mark.parametrize('event', ['换货', '退换申请', '返修', '售后工单', '补发商品', '保修申请'])
def test_missing_after_sales_data_cannot_silently_count_all_orders(event):
    reason = m.policy_refusal(f'这批订单里，涉及{event}的有多少单？', CAT)
    assert reason and '售后' in reason and '订单' in reason


@pytest.mark.parametrize('text', ['售后对账要用，2018年下单的已取消订单数。', '换成信用卡，支付记录有几笔？',
                                  '切换货币之前，请查询已送达订单的支付总额。'])
def test_department_or_switch_verb_does_not_request_an_after_sales_event(text):
    assert m.policy_refusal(text, CAT) is None
