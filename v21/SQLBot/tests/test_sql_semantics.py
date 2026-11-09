"""Source metadata and question-scope regressions, not model self-evaluations."""
import ast
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from apps.db.sql_semantics import (
    SQLContractError, question_contract, schema_semantics, uses_relative_time,
    validate_sql_contract,
    propose_dimension_join,
    needs_semantic_repair_context, structural_repair_schema,
)
from apps.db import sql_reliability as policy, sql_grounding as grounding

DDL='''CREATE TABLE clients(id INTEGER PRIMARY KEY, currency TEXT);
CREATE TABLE readings(client_id INTEGER, period TEXT, amount REAL,
PRIMARY KEY(client_id,period), FOREIGN KEY(client_id) REFERENCES clients(id));
CREATE TABLE events(client_id INT, event_date DATE, event_time TIME, note TEXT);'''


def test_declared_keys_describe_grain_and_links_without_inventing_metrics():
    result=schema_semantics(DDL,'Which clients have the highest monthly amount?','sqlite',[
        {'table':'readings','column':'amount','description':'Customer consumption per calendar month','values':'Unit: kWh'},
        {'table':'clients','column':'nonexistent','description':'must not create a field'}])
    assert {'table':'readings','one_row_per_primary_key':['client_id','period']} in result['row_grains']
    assert result['relationships'][0]['from_columns']==['client_id']
    assert result['relationships'][0]['to_columns']==['id']
    assert 'many_referencing_rows' in result['relationships'][0]['cardinality']
    assert result['field_definitions'][0]['column']=='amount'
    assert 'nonexistent' not in str(result)
    assert 'no aggregate formula inferred' in result['metric_definitions']


@pytest.mark.parametrize('sql',[
    "SELECT COUNT(*) FROM events WHERE event_date>='2026-10-01'",
    "SELECT COUNT(*) FROM readings WHERE period BETWEEN '202610' AND '202611'", # period TEXT isn't known to be a date
])
def test_scope_rejects_only_identifiable_unrequested_calendar_predicates(sql):
    if 'events' in sql:
        with pytest.raises(SQLContractError,match='没有指定'):validate_sql_contract(sql,DDL,'How many events?','sqlite')
    else:
        validate_sql_contract(sql,DDL,'How many readings?','sqlite')


@pytest.mark.parametrize('question,business,history',[
    ('How many events in 2026?','',False),
    ('How many events last month?','',False),
    ('How many events?','Only current month is in scope.',False),
    ('Only those for client 1.','',True),
])
def test_preserve_explicit_business_and_inherited_time(question,business,history):
    validate_sql_contract("SELECT COUNT(*) FROM events WHERE event_date>='2026-10-01'",DDL,question,'sqlite',business,history)


def test_monthly_measure_does_not_authorize_current_month_filter():
    assert question_contract('How many clients have monthly consumption over 1000?')['temporal_filter_requested'] is False
    assert uses_relative_time('in the year 2012') is False
    assert uses_relative_time('How many today?') is True
    assert uses_relative_time('近3个月的数量') is True
    assert question_contract('List the disparate transaction times.')['explicit_distinct_word'] is True
    assert question_contract('How many events?')['explicit_distinct_word'] is False


def test_date_projection_join_and_numeric_filters_are_not_time_restrictions():
    for sql in [
        'SELECT event_time FROM events',
        'SELECT COUNT(*) FROM events WHERE client_id=2012',
        "SELECT event_date FROM events WHERE note='2012'",
        'SELECT COUNT(*) FROM events e JOIN clients c ON e.client_id=c.id',
    ]:validate_sql_contract(sql,DDL,'List transaction times.','sqlite')


def test_mschema_decimal_comments_and_configured_links_are_preserved():
    schema='【DB_ID】 public\n【Schema】\n# Table: public.a\n[\n(id:integer),\n(amount:numeric(14,2), Original payment, not net amount)\n]\n# Table: public.b\n[\n(parent_id:integer)\n]\n【Foreign keys】\na.id=b.parent_id\n'
    result=schema_semantics(schema,'payment amount','postgres')
    assert result['field_definitions'][0]['type']=='numeric(14,2)'
    assert 'not net amount' in result['field_definitions'][0]['description']
    assert result['relationships'][0]['cardinality']=='not_supplied'


@pytest.mark.parametrize('custom,original,expected',[
    (None,'original meaning','original meaning'),
    ('','original meaning','original meaning'),
    ('override','original meaning','override'),
])
def test_actual_schema_builder_preserves_original_comment_fallback(custom,original,expected):
    source=ast.parse((ROOT/'backend/apps/datasource/crud/datasource.py').read_text(encoding='utf-8'))
    method=next(n for n in source.body if isinstance(n,ast.FunctionDef) and n.name=='get_table_schema')
    method.returns=None
    for arg in method.args.args:arg.annotation=None
    field=SimpleNamespace(field_name='amount',field_type='numeric(14,2)',custom_comment=custom,field_comment=original)
    table=SimpleNamespace(id=1,table_name='payments',custom_comment=None,table_comment=None,embedding=None)
    scope={'get_table_obj_by_ds':lambda **kwargs:[SimpleNamespace(schema='public',table=table,fields=[field])],
           'get_schema_constraints':lambda *args:{'primary_keys':[],'foreign_keys':[]},
           'settings':SimpleNamespace(TABLE_EMBEDDING_ENABLED=False)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method],type_ignores=[])),'<actual-schema-builder>','exec'),scope)
    schema,_=scope['get_table_schema'](None,None,SimpleNamespace(type='pg',table_relation=None),'amount')
    assert expected in schema
    if custom:assert original not in schema


def test_evaluator_repairs_unrequested_time_once_without_gold_in_prompt(monkeypatch):
    spec=importlib.util.spec_from_file_location('semantic_runner_test',ROOT/'tools/benchmark_semantic_sql.py')
    runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
    seen=[]
    def ask(messages,key,calls):
        seen.append(messages)
        calls.append({'messages':messages})
        return json.dumps({'sql':"SELECT event_time FROM events WHERE event_date>='2026-10-01'" if len(calls)==1 else 'SELECT DISTINCT event_time FROM events'})
    monkeypatch.setattr(runner.base,'ask',ask)
    item={'question':'List the distinct event times.','evidence':'','SQL':'GOLD_MUST_NOT_APPEAR'}
    result=runner.predict(item,DDL,'semantic_contract','unused',policy,grounding,[])
    assert result['accepted'] and len(result['calls'])==2 and len(result['guard_rejections'])==1
    assert result['sql']=='SELECT DISTINCT event_time FROM events'
    assert 'GOLD_MUST_NOT_APPEAR' not in json.dumps(seen)
    task=json.loads(seen[-1][-1]['content'])
    assert task['question_contract']['temporal_filter_requested'] is False
    assert task['schema_semantics']['relationships']


def test_declared_key_reader_excludes_hidden_fields_and_cross_schema_links():
    source=ast.parse((ROOT/'backend/apps/db/db.py').read_text(encoding='utf-8'))
    method=next(n for n in source.body if isinstance(n,ast.FunctionDef) and n.name=='get_schema_constraints')
    rows=[
        {'contype':'p','table_name':'a','columns':['id'],'target_schema':None,'target_table':None,'target_columns':[]},
        {'contype':'p','table_name':'b','columns':['id','hidden'],'target_schema':None,'target_table':None,'target_columns':[]},
        {'contype':'f','table_name':'b','columns':['parent_id'],'target_schema':'public','target_table':'a','target_columns':['id']},
        {'contype':'f','table_name':'b','columns':['hidden'],'target_schema':'public','target_table':'a','target_columns':['id']},
        {'contype':'f','table_name':'b','columns':['parent_id'],'target_schema':'private','target_table':'a','target_columns':['id']},
    ]
    calls=[]
    class Session:
        def __enter__(self):return self
        def __exit__(self,*args):return False
        def execute(self,sql,params):calls.append((sql,params));return self
        def mappings(self):return self
        def all(self):return rows
    scope={'text':lambda sql:sql,'get_session':lambda ds:Session()}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method],type_ignores=[])),'<actual-key-reader>','exec'),scope)
    result=scope['get_schema_constraints'](SimpleNamespace(type='pg'),'public',{'a':{'id'},'b':{'id','parent_id'}})
    assert result['primary_keys']==[{'table':'a','columns':['id']}]
    assert len(result['foreign_keys'])==1 and result['foreign_keys'][0]['columns']==['parent_id']
    assert calls[0][1]['table_names']==['a','b'] and ':schema_name' in calls[0][0]


def test_mschema_declared_keys_are_separate_from_user_configured_pairs():
    schema='【DB_ID】 public\n【Schema】\n# Table: public.a\n[\n(id:integer)\n]\n# Table: public.b\n[\n(parent_id:integer)\n]\n【Primary keys】\na(id)\n【Declared foreign keys】\nb.parent_id=a.id\n'
    context=schema_semantics(schema,'a id','postgres')
    assert context['row_grains']==[{'table':'a','one_row_per_primary_key':['id']}]
    assert context['relationships'][0]['source']=='declared_foreign_key_pair'


def test_unique_declared_dimension_draft_preserves_rows_nulls_and_measure_grain():
    original='SELECT currency,SUM(amount) AS total FROM readings GROUP BY currency'
    draft=propose_dimension_join(original,DDL,'sqlite')
    assert draft and 'LEFT JOIN' in draft and original.startswith('SELECT currency,')
    db=sqlite3.connect(':memory:')
    try:
        db.executescript(DDL+"INSERT INTO clients VALUES(1,'EUR'),(2,'USD');"
                         "INSERT INTO readings VALUES(1,'202601',10),(1,'202602',5),(2,'202601',7),(NULL,'202601',3);")
        rows=dict(db.execute(draft))
        assert rows=={None:3.0,'EUR':15.0,'USD':7.0}
    finally:db.close()


@pytest.mark.parametrize('sql,schema',[
    ('SELECT currency FROM readings','CREATE TABLE readings(client_id INT);CREATE TABLE clients(id INT PRIMARY KEY,currency TEXT);'),
    ('SELECT * FROM readings',DDL),
    ('WITH r AS (SELECT * FROM readings) SELECT currency FROM r',DDL),
    ('SELECT currency FROM readings JOIN clients ON readings.client_id=clients.id',DDL),
    ('SELECT unknown_meaning FROM readings',DDL),
    ('SELECT currency FROM readings','CREATE TABLE clients(id INT PRIMARY KEY,currency TEXT);CREATE TABLE other.clients(id INT PRIMARY KEY,currency TEXT);CREATE TABLE readings(client_id INT,FOREIGN KEY(client_id) REFERENCES other.clients(id));'),
])
def test_no_join_draft_when_relationship_or_scope_is_not_proven(sql,schema):
    assert propose_dimension_join(sql,schema,'sqlite') is None


def test_local_structure_repair_omits_irrelevant_semantics_despite_generic_field_word():
    feedback='SQL可靠性检查：同一查询层存在嵌套聚合。保留输出字段。'
    assert not needs_semantic_repair_context(feedback)
    assert needs_semantic_repair_context('字段/CTE 输出绑定失败：unknown')
    assert needs_semantic_repair_context('问题范围检查：unrequested month')
    schema='actual fields\n【Foreign keys】\na.id=b.id\n【Primary keys】\na(id)\n【Declared foreign keys】\nb.id=a.id\n'
    assert structural_repair_schema(schema)=='actual fields\n【Foreign keys】\na.id=b.id\n'
