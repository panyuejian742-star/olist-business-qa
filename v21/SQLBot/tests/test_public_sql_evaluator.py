"""Evaluator contracts independent of model-generated answers."""
import importlib.util
import sqlite3
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1]/'tools/benchmark_public_sql.py'
spec = importlib.util.spec_from_file_location('public_sql_benchmark',PATH)
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


def test_result_semantics():
    assert bench.equivalent([(1,'a'),(2,None)],[(2,None),(1,'a')],False)
    assert not bench.equivalent([(1,),(1,)],[(1,),(2,)],False)
    assert not bench.equivalent([(1,),(2,)],[(2,),(1,)],True)
    assert not bench.equivalent([(None,)],[(0,)],False)
    assert not bench.equivalent([(1,'x')],[('x',1)],False)
    assert bench.equivalent([(1.0,)],[(1.0000001,)],False)
    assert not bench.equivalent([(1.0,)],[(1.01,)],False)


def test_large_integer_counts_require_exact_equality():
    assert not bench.equivalent([(1000000,)],[(1000001,)],False)


def test_float_tolerance_matches_a_bijection_instead_of_greedy_rows():
    assert bench.equivalent([(0.0,),(1.5e-6,)],[(0.75e-6,),(-0.75e-6,)],False)
    assert bench.equivalent([(0.0,),(1e-6,)],[(0.0,),(-1e-6,)],False)


@pytest.fixture
def database(tmp_path):
    path = tmp_path/'test.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript('CREATE TABLE t (id INTEGER, amount REAL);INSERT INTO t VALUES(1,2.5),(2,NULL),(1,2.5);')
    return path


@pytest.mark.parametrize('sql', ['DELETE FROM t','UPDATE t SET amount=0','DROP TABLE t',
    "ATTACH DATABASE ':memory:' AS other",'PRAGMA query_only=OFF',
    "SELECT load_extension('not_allowed')",'SELECT 1; DELETE FROM t'])
def test_readonly_execution_rejects_mutations(database,sql):
    with pytest.raises(sqlite3.DatabaseError):
        bench.execute(database,sql)
    assert bench.execute(database,'SELECT COUNT(*) FROM t')==[(3,)]


def test_real_query_and_limits(database):
    assert bench.execute(database,'SELECT SUM(amount) FROM t')==[(5.0,)]
    with pytest.raises(ValueError,match='row limit'):
        bench.execute(database,'SELECT * FROM t',max_rows=1)
    with pytest.raises(sqlite3.DatabaseError,match='interrupted'):
        bench.execute(database,'WITH RECURSIVE x(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM x) SELECT SUM(i) FROM x',seconds=0.01)


def test_gold_error_and_empty_result_are_distinct(database):
    bad = bench.score(database,{'SQL':'SELECT no_column FROM t'}, {'accepted':False})
    assert bad['invalid_gold'] and not bad['correct']
    empty = bench.score(database,{'SQL':'SELECT * FROM t WHERE id=99'},
                        {'accepted':True,'sql':'SELECT * FROM t WHERE id=100'})
    assert empty['correct'] and empty['gold_empty']
    # An inner ORDER BY is not an outer result ordering requirement.
    assert bench.score(database,{'SQL':'SELECT id FROM (SELECT id FROM t ORDER BY id) q'},
                       {'accepted':True,'sql':'SELECT id FROM t'})['ordered'] is False


def test_bounded_guard_repair_never_receives_gold(monkeypatch):
    calls=[]
    def fake(messages,key,log):
        calls.append(messages)
        answer='{"sql":"SELECT SUM(SUM(x)) FROM t"}' if len(calls)==1 else '{"sql":"SELECT SUM(x) FROM t"}'
        log.append({'messages':messages,'answer':answer})
        return answer
    monkeypatch.setattr(bench,'ask',fake)
    result=bench.predict({'question':'total x','evidence':''},'CREATE TABLE t(x INT);',True,'unused')
    assert len(calls)==2 and result['accepted'] and len(result['guard_rejections'])==1
    assert result['sql']=='SELECT SUM(x) FROM t'


def test_second_guard_failure_stops(monkeypatch):
    calls=[]
    def fake(messages,key,log):
        calls.append(messages)
        return '{"sql":"SELECT SUM(SUM(x)) FROM t"}'
    monkeypatch.setattr(bench,'ask',fake)
    result=bench.predict({'question':'total x'},'CREATE TABLE t(x INT);',True,'unused')
    assert len(calls)==2 and not result['accepted'] and len(result['guard_rejections'])==2
