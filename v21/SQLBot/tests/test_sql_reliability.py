"""Correctness guard regression cases; no model, network, or application DB."""

import ast
import importlib.util
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, inspect, select
from sqlmodel import Field, Session, SQLModel, create_engine

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / 'backend/apps/db/sql_reliability.py'
spec = importlib.util.spec_from_file_location('sql_reliability', MODULE)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
import sys
sys.path.insert(0,str(ROOT/'backend'))
from apps.db import sql_grounding as grounding
from apps.db import sql_semantics as semantics


class _HistoryRow(SQLModel, table=True):
    id: int = Field(primary_key=True)
    chat_id: int
    question: str | None
    regenerate_record_id: int | None
    data: str = 'unrelated large result'


def _metric_history(service, records, *, cache='cold', statements=None):
    """Run the real history and refusal path, stopping before prompt construction."""
    tree=ast.parse((ROOT/'backend/apps/chat/task/llm.py').read_text(encoding='utf-8'))
    cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='LLMService')
    method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='generate_metric_sql')
    prefix=[]
    for node in method.body:
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='messages' for t in node.targets):break
        prefix.append(node)
    method.body=prefix+[ast.Return(value=ast.parse('history,refusal',mode='eval').body)]
    method.name='collect_history';method.decorator_list=[]
    scope={'Session':Session,'ChatRecord':_HistoryRow,'MetricPlanError':ValueError,'select':select,'inspect':inspect,
           'policy_refusal':lambda *_:None,'resolve_scope':lambda *_:{}}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method],type_ignores=[])),'metric-history','exec'),scope)
    engine = create_engine('sqlite://')
    try:
        _HistoryRow.__table__.create(engine)
        with Session(engine) as session:
            session.add_all([_HistoryRow(id=i, chat_id=r.chat_id, question=r.question,
                                         regenerate_record_id=getattr(r, 'regenerate_record_id', None))
                             for i, r in records.items()])
            session.flush()
            session.expunge_all()
            if cache != 'cold':
                # Keep strong references while testing SQLAlchemy's weak identity map.
                held = session.scalars(select(_HistoryRow)).all()
                assert len(held) == len(records)
                if cache == 'expired':
                    session.expire_all()
                elif cache == 'partial':
                    session.expire(held[0], ['question'])
            if statements is not None:
                event.listen(engine, 'before_cursor_execute',
                             lambda conn, cursor, sql, *args: statements.append(sql))
            return scope['collect_history'](service, session, {})
    finally:
        engine.dispose()


@pytest.mark.parametrize('cache,queries', [('cold', 1), ('warm', 0), ('expired', 1), ('partial', 1)])
def test_metric_history_query_budget_and_unlogged_ancestor(cache, queries):
    records = {i: SimpleNamespace(chat_id=7, question=f'q{i}') for i in range(1, 61)}
    # 59 supersedes 57 (no SQL log), which itself supersedes 54.
    records[59].regenerate_record_id = 57
    records[57].regenerate_record_id = 54
    records[53].chat_id = 8
    records[52].question = ''
    records[60].question = records[59].question = '上个月呢'
    service = SimpleNamespace(record=SimpleNamespace(id=61, chat_id=7),
                              generate_sql_logs=[SimpleNamespace(pid=i) for i in [*range(1,57),58,59,60,59]],
                              chat_question=SimpleNamespace(regenerate_record_id=None, question='商品额呢'))
    statements = []
    history, refusal = _metric_history(service, records, cache=cache, statements=statements)
    assert refusal is None
    assert history == [f'q{i}' for i in range(1,52)] + ['上个月呢', '上个月呢']
    assert len(statements) == queries
    if queries:
        assert '.data' not in statements[0].lower()
        assert 'chat_id' in statements[0].lower().split('where')[1]


@pytest.mark.parametrize('cutoff,limit,expected',[(None,1,['q1','q2','q3','q4','q5']),(None,0,['q1','q2','q3','q4','q5']),(3,3,['q1','q2'])])
def test_metric_history_keeps_all_prior_turns_in_record_order(cutoff,limit,expected):
    records={i:SimpleNamespace(id=i,chat_id=7,question=f'q{i}') for i in range(1,6)}
    records.update({6:SimpleNamespace(id=6,chat_id=8,question='foreign'),11:SimpleNamespace(id=11,chat_id=7,question='future')})
    service=SimpleNamespace(generate_sql_logs=[SimpleNamespace(pid=i) for i in [1,2,3,4,5,2,6,10,11]],
                            record=SimpleNamespace(id=10,chat_id=7),chat_question=SimpleNamespace(regenerate_record_id=cutoff,question='q10'),
                            base_message_round_count_limit=limit)
    assert _metric_history(service,records)==(expected,None)


@pytest.mark.parametrize('current,parent,expected', [
    (4, 2, [1]),                 # Regenerate the original after changing regions.
    (5, 4, [1]),                 # Regenerate that answer again.
    (6, None, [1, 5]),           # A follow-up sees the selected attempt only once.
    (7, None, [1, 5, 6]),        # A distinct follow-up can repeat the same phrase.
    (8, 6, [1, 5]),              # Regenerate a follow-up on the selected branch.
    (9, 8, [1, 5]),              # The parent may be another regeneration.
    (10, None, [1, 5, 9]),
    (11, 3, [1, 2]),             # The user explicitly returns to another branch.
])
def test_metric_regeneration_follows_the_original_branch(current, parent, expected):
    prompts = {1:'2018年1月MG州已送达订单量',2:'上个月呢',3:'2018年6月RJ州的订单量',
               4:'上个月呢',5:'那上个月呢',6:'上个月呢',7:'2018年3月SP州的订单量',
               8:'上个月呢',9:'上一个月呢'}
    parents = {4:2, 5:4, 8:6, 9:8}
    records = {i:SimpleNamespace(id=i, chat_id=7, question=q, regenerate_record_id=parents.get(i))
               for i,q in prompts.items()}
    ids = [9,1,2,3,2,4,5,6,8,7,8,None,12]
    service = SimpleNamespace(record=SimpleNamespace(id=current,chat_id=7),
                              generate_sql_logs=[SimpleNamespace(pid=i) for i in ids],
                              chat_question=SimpleNamespace(regenerate_record_id=parent,question='商品额呢'))
    history, refusal = _metric_history(service, records)
    assert refusal is None
    assert history == [prompts[i] for i in expected]


@pytest.mark.parametrize('current,expected', [(4, []), (5, ['2018年6月RJ州的订单量'])])
def test_missing_older_attempt_resets_only_its_own_history(current,expected):
    records={1: SimpleNamespace(chat_id=7,question='2017年1月SC州',regenerate_record_id=None),
             3: SimpleNamespace(chat_id=7,question='上月',regenerate_record_id=2),
             4: SimpleNamespace(chat_id=7,question='2018年6月RJ州的订单量',regenerate_record_id=None)}
    service=SimpleNamespace(record=SimpleNamespace(id=current,chat_id=7),
                            generate_sql_logs=[SimpleNamespace(pid=i) for i in records],
                            chat_question=SimpleNamespace(regenerate_record_id=None,question='2018年7月订单量'))
    assert _metric_history(service,records)==(expected,None)


@pytest.mark.parametrize('parent', [3, 4, 5, 6, 8, 9])
def test_unresolved_metric_lineage_cannot_fall_back_to_unrelated_filters(parent):
    records = {
        1:SimpleNamespace(chat_id=7, question='2017年8月SC州', regenerate_record_id=None),
        3:SimpleNamespace(chat_id=7, question='之前一月', regenerate_record_id=2),  # missing
        4:SimpleNamespace(chat_id=7, question='上月', regenerate_record_id=4),
        5:SimpleNamespace(chat_id=8, question='其他会话', regenerate_record_id=None),
        6:SimpleNamespace(chat_id=7, question='上月', regenerate_record_id=5),
    }
    service = SimpleNamespace(record=SimpleNamespace(id=8,chat_id=7),
                              generate_sql_logs=[SimpleNamespace(pid=1)],
                              chat_question=SimpleNamespace(regenerate_record_id=parent,question='订单量呢'))
    history, refusal = _metric_history(service, records)
    assert refusal and '重新生成' in refusal
    assert history == []


@pytest.mark.parametrize('sql', [
    'SELECT SUM(amount - COALESCE(SUM(refund), 0)) FROM orders',
    'SELECT COUNT(MAX(x)) FROM t',
    'SELECT SUM(ROW_NUMBER() OVER (ORDER BY x)) FROM t',
    'SELECT id FROM orders WHERE id NOT IN (SELECT order_id FROM refunds)',
    'SELECT id FROM orders WHERE NOT (id IN (SELECT order_id FROM refunds))',
    'SELECT id FROM orders WHERE id NOT IN (SELECT order_id FROM refunds '
    'WHERE order_id IS NOT NULL OR refund_amount > 0)',
    'SELECT id FROM orders WHERE id NOT IN (SELECT order_id FROM refunds '
    'WHERE refund_id IS NOT NULL)',
    'SELECT id FROM orders WHERE id NOT IN (SELECT order_id FROM refunds '
    'WHERE order_id IS NOT NULL UNION ALL SELECT other_id FROM other)',
    'SELECT id FROM orders WHERE id NOT IN (SELECT NULLIF(order_id, 1) FROM refunds '
    'WHERE order_id IS NOT NULL)',
    'SELECT id FROM orders WHERE (id, region) NOT IN (SELECT order_id, region FROM refunds)',
    'SELECT * FROM',
    'SELECT or.amount FROM orders or',
    'WITH k AS (SELECT nullable_id AS id FROM events WHERE other_id IS NOT NULL) '
    'SELECT id FROM base WHERE id NOT IN (SELECT id FROM k)',
    'WITH k AS (SELECT id FROM events WHERE id IS NOT NULL) '
    'SELECT id FROM base WHERE id NOT IN (SELECT k.id FROM other LEFT JOIN k ON other.id=k.id)',
    'WITH k AS (SELECT id FROM events WHERE id IS NOT NULL) '
    'SELECT id FROM base WHERE id NOT IN '
    '(WITH k AS (SELECT nullable_id AS id FROM events) SELECT id FROM k)',
    'WITH k AS (SELECT id FROM events WHERE id IS NOT NULL UNION ALL SELECT NULL) '
    'SELECT id FROM base WHERE id NOT IN (SELECT id FROM k)',
    'WITH keys AS (SELECT id FROM events WHERE id IS NOT NULL) '
    'SELECT id FROM base b WHERE id NOT IN (SELECT b.id FROM keys)',
    'WITH k AS (SELECT id FROM events WHERE id IS NOT NULL) '
    'SELECT id FROM base WHERE id NOT IN (SELECT id FROM public.k)',
])
def test_hazards_are_rejected(sql):
    with pytest.raises(guard.SQLReliabilityError):
        guard.validate_sql_reliability(sql, 'postgres')


@pytest.mark.parametrize('sql', [
    'SELECT SUM(amount) FROM orders',
    'SELECT SUM(SUM(amount)) OVER () FROM orders GROUP BY region',
    'SELECT SUM(amount) OVER (PARTITION BY region) FROM orders',
    'SELECT SUM((SELECT SUM(amount) FROM refunds)) FROM orders',
    'SELECT SUM(r.amount) FROM (SELECT order_id, SUM(amount) AS amount FROM refunds '
    'GROUP BY order_id) r',
    'SELECT id FROM orders o WHERE NOT EXISTS '
    '(SELECT 1 FROM refunds r WHERE r.order_id = o.id)',
    'SELECT id FROM orders WHERE id NOT IN (SELECT order_id FROM refunds '
    'WHERE order_id IS NOT NULL)',
    'SELECT id FROM orders WHERE id NOT IN (SELECT r.order_id AS x FROM refunds r '
    'WHERE (r.order_id IS NOT NULL AND r.amount > 0))',
    'SELECT id FROM orders WHERE id NOT IN (1, 2, 3)',
    'WITH r AS (SELECT SUM(amount) AS total FROM refunds) SELECT SUM(total) FROM r',
    'WITH k AS (SELECT id FROM events WHERE id IS NOT NULL) '
    'SELECT id FROM base WHERE id NOT IN (SELECT id FROM k)',
    'WITH k AS (SELECT id AS key_id FROM events WHERE id IS NOT NULL), '
    'k2 AS (SELECT key_id AS k FROM k) SELECT id FROM base WHERE id NOT IN (SELECT k FROM k2)',
    'SELECT id FROM base WHERE id NOT IN '
    '(SELECT k.id FROM (SELECT id FROM events WHERE id IS NOT NULL) k)',
])
def test_valid_queries_are_left_unchanged(sql):
    before = sql
    assert guard.validate_sql_reliability(sql, 'postgres') is None
    assert sql == before


def test_nested_aggregate_feedback_is_conditional_and_keeps_join_roles():
    sql = 'SELECT SUM(b.value - COALESCE(SUM(d.cost), 0)) FROM base b LEFT JOIN detail d ON b.id=d.parent_id'
    with pytest.raises(guard.SQLReliabilityError) as caught:
        guard.validate_sql_reliability(sql, 'postgres')
    feedback = guard.repair_feedback(caught.value)
    assert 'SUM(b.value - COALESCE(SUM(d.cost), 0))' in feedback
    assert 'FROM detail_table GROUP BY parent_key' in feedback
    assert '不能把不同含义的主键互相连接' in feedback
    assert 'detail_table' not in guard.SQL_GENERATION_SYSTEM + guard.SQL_GROUNDING_GUIDANCE
    assert sql.endswith('ON b.id=d.parent_id')  # Caller SQL is never rewritten.


def test_null_counterexample_and_explicit_null_policy():
    db = sqlite3.connect(':memory:')
    try:
        db.executescript('CREATE TABLE orders(id INTEGER);'
                         'INSERT INTO orders VALUES (1), (2), (NULL);'
                         'CREATE TABLE refunds(order_id INTEGER);'
                         'INSERT INTO refunds VALUES (1), (NULL);')
        unsafe = 'SELECT id FROM orders WHERE id NOT IN (SELECT order_id FROM refunds)'
        explicit = unsafe[:-1] + ' WHERE order_id IS NOT NULL)'
        exists = ('SELECT id FROM orders o WHERE NOT EXISTS '
                  '(SELECT 1 FROM refunds r WHERE r.order_id = o.id)')
        assert db.execute(unsafe).fetchall() == []
        with pytest.raises(guard.SQLReliabilityError):
            guard.validate_sql_reliability(unsafe, 'sqlite')
        guard.validate_sql_reliability(explicit, 'sqlite')
        assert db.execute(explicit).fetchall() == [(2,)]
        # A blind NOT EXISTS rewrite would change the left-NULL policy.
        assert db.execute(exists).fetchall() == [(2,), (None,)]
    finally:
        db.close()


def retry_loop():
    """Execute the actual orchestration block without importing app startup."""
    tree = ast.parse((ROOT / 'backend/apps/chat/task/llm.py').read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'LLMService')
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'run_task')
    block = next(n for n in ast.walk(method) if isinstance(n, ast.For)
                 and isinstance(n.target, ast.Name) and n.target.id == 'sql_attempt')
    function = ast.parse('def run(self, _session=None, in_chat=False):\n pass').body[0]
    function.body = [ast.parse('repair_message = None').body[0], block,
                     ast.parse('return full_sql_text').body[0]]
    scope = dict(SQLReliabilityError=guard.SQLReliabilityError,
                 validate_sql_reliability=guard.validate_sql_reliability,
                 validate_sql_grounding=grounding.validate_sql_grounding,
                 validate_sql_contract=semantics.validate_sql_contract,
                 SQLGroundingError=grounding.SQLGroundingError,
                 repair_feedback=guard.repair_feedback,
                 normalize_sql_answer=guard.normalize_sql_answer,
                 SingleMessageError=RuntimeError,
                 AIPromptMessage=lambda content: SimpleNamespace(content=content, sqlbot_system=True),
                 OperationEnum=SimpleNamespace(GENERATE_SQL='generate'),
                 get_sqlglot_dialect=lambda _: 'postgres',
                 trigger_log_error=lambda *_: None,
                 orjson=SimpleNamespace(dumps=lambda x: json.dumps(x).encode()))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])),
                 '<actual-run-task-retry>', 'exec'), scope)
    return scope['run']


class Answers:
    ds = SimpleNamespace(type='pg')
    chat_question = SimpleNamespace(db_schema='CREATE TABLE orders(id INT, amount REAL, x INT);')
    current_logs = {'generate': object()}

    def __init__(self, answers):
        self.answers = iter(answers)
        self.calls = []
        self.sql_message = []

    def generate_sql(self, session, repair_message=None):
        self.calls.append(repair_message)
        content = json.dumps(next(self.answers))
        yield {'content': content}
        self.sql_message.append(SimpleNamespace(content=content, sqlbot_system=False))

    def check_sql(self, session, res, operate):
        answer = json.loads(res)
        if not answer['success']:
            raise RuntimeError(answer['message'])
        return answer['sql'], answer.get('tables')


def answer(sql):
    return {'success': True, 'sql': sql, 'tables': ['orders']}


def consume(generator):
    while True:
        try:
            next(generator)
        except StopIteration as result:
            return result.value


@pytest.mark.parametrize('bad_sql', ['SELECT SUM(SUM(amount)) FROM orders',
                                     'SELECT or.amount FROM orders or'])
def test_one_repair_replaces_rejected_answer_instead_of_concatenating(bad_sql):
    bad = answer(bad_sql)
    good = answer('SELECT SUM(amount) FROM orders')
    service = Answers([bad, good])
    assert json.loads(consume(retry_loop()(service))) == good
    assert len(service.calls) == 2
    assert service.calls[0] is None
    assert '嵌套聚合' in service.calls[1] or '语法解析失败' in service.calls[1]


def test_repair_is_bounded_and_never_returns_invalid_sql():
    service = Answers([answer('SELECT SUM(SUM(x)) FROM orders')] * 3)
    with pytest.raises(RuntimeError, match='嵌套聚合'):
        consume(retry_loop()(service))
    assert len(service.calls) == 2


def test_safe_answer_and_model_refusal_do_not_trigger_repair():
    service = Answers([answer('SELECT COUNT(*) FROM orders')])
    consume(retry_loop()(service))
    assert len(service.calls) == 1
    refusal = Answers([{'success': False, 'message': '不能删除数据'}])
    with pytest.raises(RuntimeError, match='不能删除数据'):
        consume(retry_loop()(refusal))
    assert len(refusal.calls) == 1


def test_schema_binding_error_is_repaired_in_the_actual_bounded_loop():
    service=Answers([answer('SELECT o.segment FROM orders o'),answer('SELECT c.segment FROM orders o JOIN customers c ON o.customer_id=c.id')])
    service.chat_question=SimpleNamespace(db_schema='CREATE TABLE orders(id INT,customer_id INT); CREATE TABLE customers(id INT,segment TEXT);')
    result=json.loads(consume(retry_loop()(service)))
    assert len(service.calls)==2
    assert 'customers' in service.calls[1] and '字段' in service.calls[1]
    assert result['sql'].startswith('SELECT c.segment')


def test_second_schema_binding_error_stops_before_database_execution():
    service=Answers([answer('SELECT segment FROM orders')]*3)
    with pytest.raises(RuntimeError,match='字段'):
        consume(retry_loop()(service))
    assert len(service.calls)==2


def test_compact_initial_messages_preserve_business_context_without_default_examples():
    tree=ast.parse((ROOT/'backend/apps/chat/task/llm.py').read_text(encoding='utf-8'))
    cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='LLMService')
    method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='build_sql_initial_messages')
    scope={'json':json,'SQL_GENERATION_SYSTEM':guard.SQL_GENERATION_SYSTEM,
           'schema_semantics':semantics.schema_semantics,'question_contract':semantics.question_contract,
           'get_sqlglot_dialect':lambda _: 'postgres',
           'SystemPromptMessage':lambda content:SimpleNamespace(content=content),
           'HumanPromptMessage':lambda content:SimpleNamespace(content=content)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method],type_ignores=[])),'<actual-compact-initial>','exec'),scope)
    question=SimpleNamespace(engine='PostgreSQL',db_schema='CREATE TABLE t(id INT);',question='List IDs',sample_data='actual samples',
        rule='tenant constraint',terminologies='business glossary',data_training='curated example',
        custom_prompt='business instructions',lang='English')
    service=SimpleNamespace(chat_question=question,ds=SimpleNamespace(type='pg'),enable_sql_row_limit=True)
    messages=scope['build_sql_initial_messages'](service)
    context=json.loads(messages[1].content)
    assert len(messages)==2 and context['row_limit']==1000
    assert context['schema']==question.db_schema and context['sample_data']=='actual samples'
    assert context['business_rules']=='tenant constraint' and context['custom_prompt']=='business instructions'
    assert context['terminologies']=='business glossary' and context['curated_examples']=='curated example'
    service.enable_sql_row_limit=False
    assert json.loads(scope['build_sql_initial_messages'](service)[1].content)['row_limit'] is None


@pytest.mark.parametrize('wrap', [False, True])
def test_multiline_sql_json_recovery_preserves_actual_sql(wrap):
    sql = 'SELECT\n COUNT(*)\tAS n\r\nFROM orders'
    raw = '{"success": true, "sql": "' + sql + '", "tables": ["orders"]}'
    if wrap:
        raw = '```json\n' + raw + '\n```'
    normalized = guard.normalize_sql_answer(raw)
    parsed = json.loads(normalized)
    assert parsed['sql'] == sql
    assert parsed['tables'] == ['orders']
    guard.validate_sql_reliability(parsed['sql'], 'postgres')


@pytest.mark.parametrize('raw', [
    '{"success": true, "sql": "SELECT\n1", "sql": "DELETE FROM orders"}',
    '{"success": true, "sql": "SELECT\n1"} {"success": false}',
    '{"success": true, "sql": "SELECT\n1\x00"}',
    '{"success": true, "sql": "SELECT\n1}',
    'explanation {"success": true, "sql": "SELECT\n1"}',
])
def test_recovery_rejects_ambiguous_or_damaged_payloads(raw):
    assert guard.normalize_sql_answer(raw) == raw


def test_recovery_does_not_turn_write_sql_into_read_sql():
    raw = '{"success": true, "sql": "DELETE\nFROM orders"}'
    assert json.loads(guard.normalize_sql_answer(raw))['sql'] == 'DELETE\nFROM orders'
    valid = json.dumps(answer('SELECT COUNT(*) FROM orders'))
    assert guard.normalize_sql_answer(valid) == valid


def test_history_keeps_business_question_and_final_answer_without_mutating_logs():
    question = '其中只看华东，其他条件保持不变。'
    messages = [
        {'type': 'human', 'content': question + '\n' + guard.SQL_RELIABILITY_GUIDANCE},
        {'type': 'ai', 'content': 'rejected SQL', 'sqlbot_system': True},
        {'type': 'human', 'content': 'repair diagnostics', 'sqlbot_system': True},
        {'type': 'ai', 'content': 'validated SQL'},
    ]
    original = json.dumps(messages)
    assert guard.sql_conversation_history(messages) == [
        {'type': 'human', 'content': question}, {'type': 'ai', 'content': 'validated SQL'}]
    assert json.dumps(messages) == original


def test_regenerate_selects_latest_attempt_for_the_same_record():
    tree = ast.parse((ROOT / 'backend/apps/chat/task/llm.py').read_text(encoding='utf-8'))
    matches = [node for node in ast.walk(tree) if isinstance(node, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id == '_temp_log' for t in node.targets)
               and 'generate_sql_logs' in ast.unparse(node.value)]
    assert len(matches) == 2
    logs = [SimpleNamespace(pid=7, content='rejected'), SimpleNamespace(pid=9, content='other'),
            SimpleNamespace(pid=7, content='validated')]
    service = SimpleNamespace(generate_sql_logs=logs,
                              chat_question=SimpleNamespace(regenerate_record_id=7))
    for node in matches:
        scope = {'self': service}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                     '<actual-regenerate-selection>', 'exec'), scope)
        assert scope['_temp_log'] is logs[-1]


def test_ast_null_repair_hint_uses_projected_key_and_preserves_existing_filter():
    db = sqlite3.connect(':memory:')
    try:
        db.executescript('CREATE TABLE base(id INTEGER); INSERT INTO base VALUES (1),(2),(3);'
                         'CREATE TABLE events(record_id INTEGER, status TEXT);'
                         "INSERT INTO events VALUES (1,'ok'),(NULL,'ok'),(2,'ignored');")
        sql = "SELECT id FROM base WHERE id NOT IN (SELECT record_id FROM events WHERE status='ok')"
        with pytest.raises(guard.SQLReliabilityError) as caught:
            guard.validate_sql_reliability(sql, 'sqlite')
        candidate = caught.value.suggested_subquery
        assert candidate is not None
        assert candidate in str(caught.value)
        repaired = 'SELECT id FROM base WHERE id NOT IN (' + candidate + ') ORDER BY id'
        guard.validate_sql_reliability(repaired, 'sqlite')
        reference = ("SELECT id FROM base b WHERE NOT EXISTS (SELECT 1 FROM events e "
                     "WHERE e.record_id=b.id AND e.status='ok') ORDER BY id")
        assert db.execute(repaired).fetchall() == db.execute(reference).fetchall() == [(2,), (3,)]
        full_candidate = caught.value.suggested_sql
        guard.validate_sql_reliability(full_candidate, 'sqlite')
        assert sorted(db.execute(full_candidate).fetchall()) == [(2,), (3,)]
    finally:
        db.close()


@pytest.mark.parametrize('projection', ['MAX(record_id)', 'events.*'])
def test_no_ast_candidate_is_invented_for_non_column_projection(projection):
    sql = 'SELECT id FROM base WHERE id NOT IN (SELECT ' + projection + ' FROM events)'
    with pytest.raises(guard.SQLReliabilityError) as caught:
        guard.validate_sql_reliability(sql, 'postgres')
    assert caught.value.suggested_subquery is None


def test_compact_repair_preserves_business_history_and_actual_diagnostics():
    tree = ast.parse((ROOT / 'backend/apps/chat/task/llm.py').read_text(encoding='utf-8'))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'LLMService')
    method = next(node for node in cls.body if isinstance(node, ast.FunctionDef)
                  and node.name == 'build_sql_repair_messages')
    def message(kind, internal=False):
        return lambda content: SimpleNamespace(type=kind, content=content, sqlbot_system=internal)
    scope = {'json': json, 'sql_conversation_history': guard.sql_conversation_history,
             'schema_semantics':semantics.schema_semantics,'question_contract':semantics.question_contract,
             'get_sqlglot_dialect':lambda _: 'postgres',
             'propose_dimension_join':semantics.propose_dimension_join,'normalize_sql_answer':guard.normalize_sql_answer,
             'needs_semantic_repair_context':semantics.needs_semantic_repair_context,'structural_repair_schema':semantics.structural_repair_schema,
             'extract_nested_json':lambda content:content.removeprefix('```json\n').removesuffix('\n```'),
             'SQL_REPAIR_SYSTEM': guard.SQL_REPAIR_SYSTEM,
             'SystemPromptMessage': message('system', True), 'HumanPromptMessage': message('human', True),
             'HumanMessage': message('human'), 'AIMessage': message('ai')}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
                 '<actual-compact-repair>', 'exec'), scope)
    question = '统计没有关联事件的记录数。'
    service = SimpleNamespace(
        ds=SimpleNamespace(type='pg'),
        chat_question=SimpleNamespace(db_schema='CREATE TABLE sentinels(id INT);', question=question,
                                      rule=None, terminologies=None, custom_prompt=None),
        sql_message=[message('system', True)('old verbose prompt'),
                     message('human')(question + '\n' + guard.SQL_RELIABILITY_GUIDANCE),
                     message('ai', True)('rejected answer')])
    messages = scope['build_sql_repair_messages'](service, 'actual diagnostic')
    task = json.loads(messages[-1].content)
    assert messages[-1].sqlbot_system is True
    assert messages[-2].content == question
    assert task['original_answer'] == 'rejected answer'
    assert task['validation_feedback'] == 'actual diagnostic'
    assert task['schema'] == service.chat_question.db_schema
    assert all('old verbose prompt' not in item.content for item in messages)
    messages.append(message('ai')('validated answer'))
    assert guard.sql_conversation_history([vars(item) for item in messages]) == [
        {'type': 'human', 'content': question, 'sqlbot_system': False},
        {'type': 'ai', 'content': 'validated answer', 'sqlbot_system': False}]
    service.chat_question.db_schema='CREATE TABLE clients(id INT PRIMARY KEY,currency TEXT); CREATE TABLE readings(client_id INT, FOREIGN KEY(client_id) REFERENCES clients(id));'
    service.sql_message[-1].content='```json\n'+json.dumps(answer('SELECT currency FROM readings'))+'\n```'
    repaired=scope['build_sql_repair_messages'](service,'字段/CTE 输出绑定失败：currency')
    repair_task=json.loads(repaired[-1].content)
    assert 'LEFT JOIN' in repair_task['declared_key_join_draft']
    assert repair_task['original_answer'].startswith('```json')  # Raw audit answer retained.
