"""Order selection by payment membership, distinct from a record subtotal."""
import pytest

from test_metric_query import CAT, m, db, filtered_db, mixed_payment_db, filtered_execute


@pytest.mark.parametrize('method, expected', [
    ('信用卡', 240), ('银行票据', 310), ('代金券', 70), ('借记卡', None),
])
def test_include_other_methods_uses_each_qualifying_order_once(mixed_payment_db, method, expected):
    conn = mixed_payment_db
    # O1 has two card records, and O1/O6 have equal order totals. Neither
    # summing a join nor SUM(DISTINCT amount) can give the right answer.
    conn.execute("UPDATE business.order_metrics SET order_payment_total_brl=120 WHERE order_id='O6'")
    q = f'2017年1月SP州已送达订单中，使用过{method}的订单，整单支付金额合计多少？包括其他支付方式。'
    rows, sql, _ = filtered_execute(conn, q)
    assert rows == [(expected,)]
    assert 'EXISTS' in sql and 'order_payment_total_brl' in sql and 'JOIN' not in sql


@pytest.mark.parametrize('scope', [
    '同一订单的其他付款方式也计入', '所有支付方式都算上', '也算入其他方式付的金额',
])
def test_membership_preserves_month_and_group(mixed_payment_db, scope):
    q = f'2017年1月已送达订单，包含信用卡支付记录的订单，按客户州汇总整单支付总额，{scope}。'
    rows, _, _ = filtered_execute(mixed_payment_db, q)
    assert rows == [('SP', 120)]


@pytest.mark.parametrize('part', [
    '只算信用卡的支付记录', '信用卡支付记录的金额', '仅统计信用卡', '单笔支付金额超过30的信用卡',
    '按支付方式分组，使用信用卡', '没有使用信用卡', '用过信用卡或借记卡', '只使用过信用卡',
])
def test_unsupported_or_contradictory_payment_population_does_not_broaden(part):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(f'2017年2月已送达订单，{part}，整单支付总额是多少？包括其他支付方式。', [], CAT)


@pytest.mark.parametrize('tail', ['不计入其他支付方式', '别把其他支付方式算进去', '其他支付方式不算', ''])
def test_method_without_clear_inclusion_remains_ambiguous(tail):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(f'2017年2月使用过借记卡的已送达订单，整单支付总额是多少？{tail}', [], CAT)


@pytest.mark.parametrize('qualifier', ['至少两条付款记录', '不少于2笔支付记录', '两笔以上付款'])
def test_count_orders_not_installments_or_payment_lines(mixed_payment_db, qualifier):
    q = f'2017年1月已送达订单有几单拆成多笔付款？{qualifier}记作一单。'
    rows, sql, _ = filtered_execute(mixed_payment_db, q)
    assert rows == [(1,)] and 'multi_payment_delivered_flag' in sql


@pytest.mark.parametrize('qualifier', ['至少三条支付记录', '恰好两条支付记录', '两笔分期', '至少两种支付方式'])
def test_conflicting_count_definition_must_not_be_ignored(qualifier):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(f'2017年1月已送达订单中有多少单有多笔支付记录？{qualifier}算一单。', [], CAT)


@pytest.mark.parametrize('unit', ['商品成交额，不含运费', '商品成交额，运费不计入', '扣除运费的商品成交额'])
def test_product_projection_glosses_do_not_create_a_field(unit):
    q = f'2017年1月下单的订单，按商品成交额降序列出客户州、{unit}。'
    scope = m.resolve_scope(q, [], CAT)
    assert scope['grouping_override'] == ['state'] and scope['metric_hints'] == ['gmv']


@pytest.mark.parametrize('unknown', ['配送费用', '运费金额', '净额', '含运费', '不含运费和折扣'])
def test_extra_fields_cannot_be_discarded_as_measure_glosses(unknown):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年4月按商品成交额降序列出品类、商品成交额，'+unknown+'。', [], CAT)


@pytest.mark.parametrize('columns', ['全部状态的订单数、其中已送达的订单数', '全部订单量和已送达订单数'])
def test_population_and_subset_are_two_measures(columns):
    question = '2017年按月份从早到晚，返回月份、'+columns+'。'
    scope = m.resolve_scope(question, [], CAT)
    assert scope['metric_hints'] == ['orders', 'delivered_orders']
    assert not scope.get('filters')


@pytest.mark.parametrize('unit', ['支付记录的金额合计', '这些记录的金额加起来', '该方式的支付记录金额合计'])
def test_record_amount_uses_method_context(unit, mixed_payment_db):
    q = f'2017年1月已送达订单，只看银行票据支付记录，{unit}是多少？'
    assert filtered_execute(mixed_payment_db, q)[0] == [(100,)]


def test_order_amount_can_filter_multi_item_totals_by_month(filtered_db):
    q = '2017年上半年，按月份统计订单支付总额超过60的已送达订单一共卖出了多少件商品？'
    rows, sql, _ = filtered_execute(filtered_db, q)
    assert rows == [('2017-01', 3)]
    assert 'delivered_item_count' in sql and 'JOIN' not in sql


def test_national_scope_removes_previous_state_but_retains_time():
    scope = m.resolve_scope('改看全国的订单量。', ['2017年1月SP州的订单数。'], CAT)
    assert scope['state'] is None and scope['period'] == ['2017-01','2017-02']


@pytest.mark.parametrize('dimension', ['客户州', '月份'])
def test_leading_rank_count_becomes_a_bound_not_a_period(dimension):
    q = f'2017年哪两个{dimension}的商品成交额最高？按商品成交额降序列出{dimension}和商品成交额。'
    scope = m.resolve_scope(q, [], CAT)
    assert scope['rank_limit'] == 2 and scope['period']==['2017-01','2018-01']
    assert scope['grouping_override'] == ['month' if dimension=='月份' else 'state']


def test_preposed_ranking_keeps_intervening_scope():
    q = '2017年哪四个月SP州下单的已送达订单支付总额最高？'
    scope = m.resolve_scope(q, [], CAT)
    assert scope['period'] == ['2017-01', '2018-01'] and scope['state'] == 'SP'
    assert scope['rank_limit'] == 4 and scope['grouping_override'] == ['month']


@pytest.mark.parametrize('period', ['上个月', '去年同月', '最近几个月', '五月份'])
def test_incomplete_period_does_not_become_a_year_or_ranking(period):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(f'2017年{period}的订单数是多少？', [], CAT)


@pytest.mark.parametrize('seed', [719, 3083, 19021])
def test_order_cohort_against_a_python_ledger(mixed_payment_db, seed):
    """Change the data, not just the wording. Include ties, duplicates and empty sets."""
    import random
    rng = random.Random(seed)
    conn = mixed_payment_db
    methods = {'信用卡':'credit_card', '借记卡':'debit_card', '银行票据':'boleto', '代金券':'voucher'}
    ledger = []
    for i in range(140):
        oid = 'test-' + str(i)
        month = rng.choice(['2018-03', '2018-04'])
        state = rng.choice(['PR', 'BA'])
        units = rng.randint(1, 7)
        tenders = [(rng.choice(list(methods.values())), rng.randint(1, 10)*5)
                   for j in range(rng.randint(0, 5))]
        total = sum(cents for _, cents in tenders)
        ledger.append((month, state, units, total, {mode for mode, _ in tenders}))
        conn.execute("""INSERT INTO business.order_metrics
            (order_id, order_month, customer_state, delivered_flag, order_status,
             delivered_item_count, order_payment_total_brl, multi_payment_delivered_flag)
            VALUES (?,?,?,1,'delivered',?,?,?)""",
            (oid, month, state, units, total or None, int(len(tenders)>=2)))
        conn.executemany("""INSERT INTO business.delivered_payments
            (order_id, order_month, customer_state, payment_type, payment_record_value_brl)
            VALUES (?,?,?,?,?)""", [(oid,month,state,mode,amt) for mode,amt in tenders])
    for n in [3,4,5]:
        for st in ['PR','BA']:
            prefix = f'2018年{n}月{st}州的已送达订单中，'
            cohort = [r for r in ledger if r[0]==f'2018-{n:02}' and r[1]==st]
            for word, code in methods.items():
                q = prefix + f'有{word}支付记录的订单，查询整单支付总额，其他方式也计入。'
                expect = sum(r[3] for r in cohort if code in r[4]) or None
                assert filtered_execute(conn, q, 'buyers')[0] == [(expect,)]
            for threshold in [0,55,120,999]:
                q = prefix + f'整单支付总额超过{threshold} BRL的卖出了多少件商品？'
                expect = sum(r[2] for r in cohort if r[3] > threshold)
                assert filtered_execute(conn, q, 'payments')[0] == [(expect,)]


@pytest.mark.parametrize('missing', ['运输商', '承运公司', '快递公司', '物流商', '好评率', '二星评价', '推广费用', '平台佣金'])
def test_unavailable_filters_must_not_turn_into_unconditional_counts(missing):
    assert m.policy_refusal(f'按照{missing}看各组的已送达订单数。', CAT)


def test_multiple_status_counts_cannot_turn_into_a_rate():
    assert m.policy_refusal('所有订单下单总数和其中取消了多少单？', CAT)


def test_unmodeled_record_predicate_must_not_drop_from_order_threshold():
    history = ['2017年1月已送达订单的订单支付总额大于90的订单数']
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('上述订单里，单笔金额不足30的支付记录金额合计。', history, CAT)


def test_recipient_month_is_not_the_previous_purchase_month():
    scope = m.resolve_scope('改按实际送达的月份看，商品成交额？', ['2017年第一季度下单的订单数'], CAT)
    assert scope['date_basis'] == 'delivery'


def test_breakdown_preserves_order_population(filtered_db):
    history = ['2017年1月已送达的订单中，订单支付总额超过90 BRL的有多少单？']
    q = '按客户州拆开看，已送达订单数。'
    assert filtered_execute(filtered_db, q, 'gmv', history)[0]==[('SP',1)]


def test_shift_verb_crosses_year():
    scope=m.resolve_scope('往前推一个月，支付总额是多少？',['2018年1月下单的已送达订单数'], CAT)
    assert scope['period']==['2017-12','2018-01']
