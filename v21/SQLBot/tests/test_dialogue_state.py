"""Multi-turn state, projection, typed role reconciliation, and their failure boundaries."""
import json

import pytest
import sqlglot

from test_metric_query import CAT, db, filtered_db, filtered_execute, m


@pytest.mark.parametrize('lead', ['接着', '接下来请', '然后', '随后，', '再', '下一步'])
@pytest.mark.parametrize('edit', ['去掉客户州限制', '把地区条件取消', '清除州筛选'])
def test_clear_sticks_through_replay_and_crosses_year(lead, edit):
    first = '以实际收货月计算，2016年12月RJ州，商品成交额。'
    second = lead + edit + '，时间不变，查询支付总额。'
    current = m.resolve_scope(second, [first], CAT)
    assert current['state'] is None and current['period'] == ['2016-12', '2017-01']
    for steps in range(1, 4):
        history = [first, second] + ['再往后一个月呢？'] * (steps - 1)
        x = m.resolve_scope('下个月的商品成交额呢？', history, CAT)
        assert x['state'] is None and x['date_basis'] == 'delivery'
        assert x['period'][0] == f'2017-{steps:02d}' and x['metric_hint'] == 'gmv'


def test_replay_clears_one_dimension_without_losing_amount_or_status(filtered_db):
    history = ['2016年12月RJ州订单支付总额高于80 BRL的已送达订单有多少单？',
               '然后去掉客户州条件，其他条件不变，查询订单数。']
    rows, _, scope = filtered_execute(filtered_db, '改到下个月，其他条件不变，查询订单数。', history=history)
    assert rows == [(1,)] and scope['state'] is None
    assert {f['field'] for f in scope['filters']} == {'order_status', 'order_payment_total'}
    next_edit = '接着清除订单支付总额限制，其他条件不变，查询订单数。'
    now = m.resolve_scope(next_edit, history + ['那下月呢？'], CAT)
    assert [f['field'] for f in now['filters']] == ['order_status']


def test_no_stale_measure_across_topic_boundary():
    before = ['2017年5月RS州按月份汇总商品成交额。']
    reset = '换个话题，2018年1月订单数。'
    scope = m.resolve_scope('下个月呢？', before + [reset], CAT)
    assert scope['state'] is None and scope['metric_hint'] == 'orders'
    prompt = m.planner_task('下个月呢？', before + [reset], CAT, scope)
    assert prompt['recent_user_questions'] == [reset]
    assert m.planner_task(reset, before, CAT)['recent_user_questions'] == []


@pytest.mark.parametrize('edit', ['然后不要清除客户州条件', '接着去掉客户州和金额限制',
                                   '接下来取消未知字段筛选', '随后去掉州限制，改为SP州'])
def test_untrusted_removal_invalidates_dependent_turn(edit):
    first = '2017年9月SC州订单数。'
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(edit + '，订单数。', [first], CAT)
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('那下个月呢？', [first, edit + '，订单数。'], CAT)


@pytest.mark.parametrize('method,expected', [('信用卡', (1, 70)), ('银行票据', (1, 70)), ('', (2, 140))])
@pytest.mark.parametrize('currency', ['BRL', 'brl', '雷亚尔'])
@pytest.mark.parametrize('join', ['？', '。', '，'])
def test_payment_tally_and_amount_share_the_same_rows(filtered_db, method, expected, currency, join):
    text = f'2017年1月已送达订单的{method}支付记录，单笔支付金额高于55 BRL的有多少笔{join}合计多少{currency}？'
    rows, _, scope = filtered_execute(filtered_db, text)
    assert scope['metric_hints'] == ['payment_records', 'payments']
    assert rows == [expected]


@pytest.mark.parametrize('text', ['订单数合计多少BRL？', '支付记录多少笔？合计多少美元？',
                                  '信用卡支付记录，单笔金额超过20 BRL的有多少笔？整单支付总额是多少？',
                                  '信用卡支付记录有多少笔？查询订单数。合计多少BRL？'])
def test_do_not_supply_a_missing_amount_subject(text):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年1月已送达订单的' + text, [], CAT)


@pytest.mark.parametrize('kind', ['信用评分', '信用分', '征信分数', '信用评级', 'credit score'])
def test_credit_data_is_not_a_review(kind):
    message = m.policy_refusal(f'客户{kind}达到650的订单数', CAT)
    assert message and '信用' in message and '星级' not in message
    assert '星级' in m.policy_refusal('用信用卡支付的订单里商品评分为五星的订单数', CAT)
    assert not m.policy_refusal('信用卡支付记录的笔数', CAT)


@pytest.mark.parametrize('take,n', [('取前一个月', 1), ('留前两个月', 2), ('只保留前3个月份', 3), ('返回前四个月', 4)])
@pytest.mark.parametrize('direction,desc', [('从小到大', False), ('降序', True)])
def test_month_ranking_is_not_a_shift(take, n, direction, desc):
    q = f'按商品成交额{direction}{take}。依次给出月份、商品成交额。'
    s = m.resolve_scope(q, ['2017年上半年按月汇总商品成交额'], CAT)
    assert s['period'] == ['2017-01', '2017-07'] and s['rank_limit'] == n
    assert s['grouping_override'] == ['month'] and s['ordering'] == {'keys': ['gmv'], 'descending': desc}
    assert m.resolve_scope('再往前一个月。', ['2017年2月支付总额。'], CAT)['period'][0] == '2017-01'


def test_cannot_rank_states_as_months():
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('2017年按客户州统计订单数，按订单数降序取前两个月，返回客户州、订单数。', [], CAT)


@pytest.mark.parametrize('alias,metric,projection', [('销量', 'items', '商品销量'), ('单量', 'delivered_orders', '已送达订单数'),
                                                     ('客单价', 'aov', '支付客单价'), ('买家数', 'buyers', '去重成交买家数')])
def test_sort_shorthand_binds_to_the_projected_column(alias, metric, projection):
    q = f'2017年1月至2月，按月份看数据。按{alias}从多到少取前1名，列出月份、商品成交额、{projection}。'
    s = m.resolve_scope(q, [], CAT)
    assert s['ordering']['keys'] == [metric] and s['metric_hints'] == ['gmv', metric]


@pytest.mark.parametrize('alias,cols', [('销量','订单数'), ('销量','每单平均商品件数'),
                                         ('单量','全部状态订单数、已送达订单数'), ('金额','支付总额、商品成交额')])
def test_do_not_rank_a_hidden_or_ambiguous_column(alias, cols):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope(f'2017年按月份分组，按{alias}降序，返回月份、{cols}。', [], CAT)


@pytest.mark.parametrize('dim', ['month','state','payment_type','category'])
@pytest.mark.parametrize('swap', ['dim', 'metric', 'both'])
def test_column_roles_can_be_repaired_only_by_conserving_the_exact_projection(dim, swap):
    count, value = ('items', 'gmv') if dim == 'category' else ('orders', 'payments')
    scope = {'grouping_override': [dim], 'metric_hints': [count, value], 'rank_limit': 4,
             'ordering': {'keys': [value], 'descending': True}}
    cols = {'dim': ([value, dim, count], []), 'metric': ([value], [count, dim]),
            'both': ([dim], [value, count])}
    metrics, dimensions = cols[swap]
    raw = json.dumps(dict(metrics=metrics, dimensions=dimensions, top=4, sort_by=value))
    with pytest.raises(m.MetricPlanError):
        m.parse_plan(raw, CAT)
    result = m.parse_plan(raw, CAT, scope)
    assert result['metrics'] == [count, value] and result['dimensions'] == [dim]


@pytest.mark.parametrize('metrics,dimensions', [(['month','orders'], []), (['month','orders','payments'], ['month']),
                                                (['month','orders','payments'], ['state']), (['orders','payments','x'], []),
                                                (['month','orders','payments',None], []), (['month','orders',{}], [])])
def test_no_role_repair_on_missing_unknown_or_duplicate_columns(metrics, dimensions):
    scope = {'grouping_override': ['month'], 'metric_hints': ['orders','payments']}
    with pytest.raises(m.MetricPlanError):
        m.parse_plan(json.dumps(dict(metrics=metrics, dimensions=dimensions)), CAT, scope)


def test_repaired_plan_ranks_by_measure_not_display_order(db):
    q = '2017年上半年，按支付总额降序只保留前一个月，返回下单月、商品成交额、支付总额。'
    s = m.resolve_scope(q, [], CAT)
    raw = json.dumps(dict(metrics=['payments','month','gmv'], dimensions=[], sort_by='payments DESC', top=1))
    p = m.parse_plan(raw, CAT, s)
    sql = m.compile_plan(p, s, CAT)['sql']
    assert db.execute(sqlglot.transpile(sql, read='postgres', write='sqlite')[0]).fetchall() == [('2017-01',160,190)]


@pytest.mark.parametrize('edit', ['然后解除客户州限制，时间不变。', '接着把地区限制取消。', '接着取消州筛选，其余不变。'])
def test_scope_only_edit_keeps_last_single_output(edit):
    start = '2017年12月SC州按实际收货月统计，商品成交额。'
    current = m.resolve_scope(edit, [start], CAT)
    assert current['metric_hint'] == 'gmv' and current['state'] is None
    future = m.resolve_scope('下个月呢？', [start,edit], CAT)
    assert future['period'][0] == '2018-01' and future['metric_hint'] == 'gmv'
    assert future['state'] is None and future['date_basis'] == 'delivery'


@pytest.mark.parametrize('subject', ['信用评分良好的', '已发生售后申请的', '五星评价的'])
def test_unavailable_subject_cannot_silently_disappear(subject):
    blocked = f'2017年4月SC州{subject}订单数。'
    assert m.policy_refusal(blocked, CAT)
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('那下个月的支付总额呢？', [blocked], CAT)
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('再往后一个月呢？', [blocked,'下个月支付总额呢？'], CAT)
    ok = m.resolve_scope('新问题，2017年8月订单数。', [blocked], CAT)
    assert ok['period'][0] == '2017-08' and ok['state'] is None


@pytest.mark.parametrize('text', ['那么合计多少BRL？','这些记录总计多少雷亚尔？','一共多少 BRL 呢？'])
def test_elliptical_amount_in_a_separate_turn(filtered_db,text):
    first = '2017年1月已送达订单里，单笔金额高于55BRL的信用卡支付记录有多少笔？'
    rows, _, state = filtered_execute(filtered_db,text,history=[first])
    assert rows == [(70,)] and state['metric_hint']=='payments'
    assert {f['field'] for f in state['filters']} == {'payment_type','payment_record_value','order_status'}


@pytest.mark.parametrize('prior', ['2017年2月订单数。','2017年2月信用卡支付的已送达订单数。','2017年2月按支付方式分组统计已送达支付记录笔数。'])
def test_no_ambiguous_cross_turn_currency_binding(prior):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('合计多少BRL？', [prior], CAT)


@pytest.mark.parametrize('previous', [[], ['2017年2月订单数。'], ['2017年全年订单数。']])
def test_demonstrative_period_needs_matching_prior_window(previous):
    with pytest.raises(m.MetricPlanError):
        m.resolve_scope('在这半年里按月统计支付总额。', previous, CAT)


@pytest.mark.parametrize('extra', [dict(sort_by='orders'),dict(top=1),dict(sort_by='payments ASC'),dict(top=True)])
def test_inconsistent_rank_cannot_be_fixed_by_reassigning_columns(extra):
    scope = {'grouping_override':['month'],'metric_hints':['orders','payments'],'rank_limit':3,
             'ordering':{'keys':['payments'],'descending':True}}
    raw = json.dumps(dict(metrics=['payments','orders','month'],dimensions=[], **extra))
    with pytest.raises(m.MetricPlanError):
        m.parse_plan(raw, CAT, scope)


def test_multiple_dimensions_and_three_metrics_are_not_rejected_by_raw_array_length():
    scope = {'grouping_override':['state','month'],'metric_hints':['gmv','orders','payments']}
    raw = json.dumps(dict(metrics=['month','orders','state','gmv','payments'],dimensions=[]))
    plan = m.parse_plan(raw,CAT,scope)
    assert plan['dimensions'] == ['state','month'] and plan['metrics'] == ['gmv','orders','payments']

def test_cross_view_projection_cannot_be_auto_repaired():
    scope = {'grouping_override':['category'], 'metric_hints':['payments']}
    with pytest.raises(m.MetricPlanError):
        m.parse_plan('{"metrics":["category","payments"],"dimensions":[]}', CAT, scope)
