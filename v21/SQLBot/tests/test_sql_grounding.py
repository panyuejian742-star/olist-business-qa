"""Schema binding invariants and data counterexamples, without model calls."""
import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('grounding_contract',ROOT/'backend/apps/db/sql_grounding.py')
g=importlib.util.module_from_spec(spec);sys.modules[spec.name]=g;spec.loader.exec_module(g)
DDL='''CREATE TABLE customers(id INTEGER PRIMARY KEY, segment TEXT, country TEXT);
CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL);
CREATE TABLE refunds(id INTEGER, order_id INTEGER, amount REAL);'''


@pytest.mark.parametrize('sql',[
    'SELECT segment FROM orders',
    'SELECT o.segment FROM orders o',
    'SELECT missing.amount FROM orders o',
    'SELECT id FROM orders o JOIN customers c ON o.customer_id=c.id',
    'SELECT COUNT(*) FROM missing',
    "SELECT 'unterminated FROM orders",
    'SELECT id FROM orders; SELECT missing FROM customers',
    'DELETE FROM orders',
    'WITH s AS (SELECT id FROM orders) SELECT s.amount FROM s',
    'WITH s AS (SELECT id FROM orders) SELECT id FROM (WITH s AS (SELECT amount FROM orders) SELECT s.id FROM s) q',
])
def test_reject_unknown_or_ambiguous_bindings(sql):
    with pytest.raises(g.SQLGroundingError):g.validate_sql_grounding(sql,DDL,'sqlite')


@pytest.mark.parametrize('sql',[
    'SELECT c.segment, SUM(o.amount) FROM orders o JOIN customers c ON o.customer_id=c.id GROUP BY c.segment',
    'WITH s(k,total) AS (SELECT customer_id,SUM(amount) FROM orders GROUP BY customer_id) SELECT c.segment,s.total FROM s JOIN customers c ON c.id=s.k',
    'SELECT o.id FROM orders o WHERE EXISTS(SELECT 1 FROM refunds r WHERE r.order_id=o.id)',
    'SELECT customer_id, SUM(amount) AS total FROM orders GROUP BY customer_id ORDER BY total DESC',
    'SELECT o.* FROM orders o',
    'SELECT SUM(SUM(amount)) OVER() FROM orders GROUP BY customer_id',
    'SELECT o.id FROM orders o, customers c WHERE o.customer_id=c.id',
    'SELECT o.id FROM orders o CROSS JOIN (SELECT COUNT(*) AS n FROM customers) c',
    'SELECT id FROM orders NATURAL JOIN customers',
])
def test_accept_valid_scopes_without_changing_sql(sql):
    before=sql
    g.validate_sql_grounding(sql,DDL,'sqlite')
    assert sql==before


def test_missing_join_requires_explicit_cartesian_intent():
    with pytest.raises(g.SQLGroundingError,match='联表缺少'):
        g.validate_sql_grounding('SELECT o.id FROM orders o JOIN customers c',DDL,'sqlite')


@pytest.fixture
def sqlite_orders():
    db = sqlite3.connect(':memory:')
    try:
        db.executescript(DDL + """
            INSERT INTO orders VALUES (1,2,10),(2,1,20),(3,1,30);
            INSERT INTO customers VALUES (1,'A','US'),(2,'B','BR'),(4,'C','US');
            INSERT INTO refunds VALUES (1,2,10),(2,2,99);
        """)
        yield db
    finally:
        db.close()


@pytest.mark.parametrize('sql,expected', [
    ('SELECT ID,c.segment FROM "Orders" o NATURAL LEFT JOIN main.customers c ORDER BY id',
     [(1,'A'), (2,'B'), (3,None)]),
    # Two columns are common. Matching only id would also return order 2.
    ('SELECT id,amount FROM orders NATURAL JOIN refunds', [(1,10)]),
    ('SELECT id FROM orders NATURAL JOIN customers NATURAL JOIN refunds', [(1,)]),
    ('WITH o AS (SELECT id FROM orders) SELECT id FROM o NATURAL JOIN customers ORDER BY id',
     [(1,), (2,)]),
    ('WITH o(id) AS (SELECT customer_id FROM orders) SELECT id FROM o NATURAL JOIN customers ORDER BY id',
     [(1,), (1,), (2,)]),
    ('WITH o AS (SELECT * FROM orders) SELECT id FROM o NATURAL JOIN customers ORDER BY id',
     [(1,), (2,)]),
    ('SELECT o.id FROM orders o NATURAL JOIN customers c JOIN refunds r ON r.order_id=o.id',
     [(2,), (2,)]),
    ('SELECT id FROM orders o NATURAL JOIN customers c JOIN (SELECT order_id FROM refunds) r ON r.order_id=o.id',
     [(2,), (2,)]),
    ('SELECT id FROM orders NATURAL JOIN customers JOIN refunds USING(id) ORDER BY id',
     [(1,), (2,)]),
])
def test_natural_join_binds_only_shared_output_names(sqlite_orders, sql, expected):
    assert sqlite_orders.execute(sql).fetchall() == expected
    g.validate_sql_grounding(sql, DDL, 'sqlite')


def test_implicit_keys_are_confined_to_the_validation_tree(monkeypatch, sqlite_orders):
    sql = 'SELECT id FROM "Orders" NATURAL JOIN customers ORDER BY id'
    catalog = g.catalog_from_schema(DDL, 'sqlite')
    parsed = g.sqlglot.parse(sql, read='sqlite')
    original = parsed[0].dump()
    monkeypatch.setattr(g.sqlglot, 'parse', lambda *a, **kw: parsed)
    g.validate_sql_grounding(sql, catalog, 'sqlite')
    assert parsed[0].dump() == original
    assert sqlite_orders.execute(sql).fetchall() == [(1,), (2,)]


@pytest.mark.parametrize('sql', [
    'SELECT id FROM orders NATURAL JOIN customers c JOIN refunds r ON r.order_id=orders.id',
    'SELECT id FROM orders o JOIN customers c ON o.customer_id=c.id NATURAL JOIN refunds',
    'SELECT amount FROM orders o NATURAL JOIN refunds r JOIN orders x ON x.id=o.id',
    'SELECT id FROM orders NATURAL JOIN missing',
    'SELECT missing FROM orders NATURAL JOIN customers',
    'SELECT c.amount FROM orders NATURAL JOIN customers c',
    'WITH orders AS (SELECT id FROM customers) SELECT amount FROM orders NATURAL JOIN customers',
    'SELECT orders.id FROM orders NATURAL JOIN customers ON orders.id=customers.id',
    'SELECT id FROM orders NATURAL JOIN customers USING(id)',
])
def test_natural_join_does_not_mask_invalid_bindings(sqlite_orders, sql):
    with pytest.raises(sqlite3.OperationalError):
        sqlite_orders.execute(sql)
    with pytest.raises(g.SQLGroundingError):
        g.validate_sql_grounding(sql, DDL, 'sqlite')


def test_natural_join_without_common_columns_needs_explicit_cross(sqlite_orders):
    ddl = DDL + 'CREATE TABLE flags(flag TEXT);'
    sqlite_orders.executescript("CREATE TABLE flags(flag TEXT); INSERT INTO flags VALUES ('a'),('b');")
    sql = 'SELECT COUNT(*) FROM orders NATURAL JOIN flags'
    assert sqlite_orders.execute(sql).fetchone() == (6,)
    with pytest.raises(g.SQLGroundingError, match='CROSS JOIN'):
        g.validate_sql_grounding(sql, ddl, 'sqlite')
    g.validate_sql_grounding('SELECT COUNT(*) FROM orders CROSS JOIN flags', ddl, 'sqlite')


def test_case_sensitive_postgres_and_case_insensitive_sqlite():
    ddl='CREATE TABLE "People" ("Name" TEXT);'
    g.validate_sql_grounding('SELECT "Name" FROM "People"',ddl,'postgres')
    with pytest.raises(g.SQLGroundingError):g.validate_sql_grounding('SELECT name FROM "People"',ddl,'postgres')
    g.validate_sql_grounding('SELECT name FROM people',ddl,'sqlite')


def test_timestamp_truncation_requires_a_complete_date_but_text_month_is_valid():
    ddl='CREATE TABLE t(d DATE, ym TEXT);'
    with pytest.raises(g.SQLGroundingError,match='不完整'):
        g.validate_sql_grounding("SELECT d FROM t WHERE DATE_TRUNC('month',d)='2026-09'",ddl,'postgres')
    g.validate_sql_grounding("SELECT d FROM t WHERE DATE_TRUNC('month',d)='2026-09-01'",ddl,'postgres')
    g.validate_sql_grounding("SELECT d FROM t WHERE TO_CHAR(d,'YYYY-MM')='2026-09'",ddl,'postgres')
    g.validate_sql_grounding("SELECT ym FROM t WHERE ym='2026-09'",ddl,'postgres')


def test_mschema_uses_only_supplied_fields_and_reports_real_owners():
    schema='【DB_ID】 public\n【Schema】\n# Table: public.orders\n[\n(id:bigint),\n(amount:numeric(12, 2), amount)\n]\n# Table: public.customers\n[\n(id:bigint),\n(segment:text, client segment)\n]\n'
    with pytest.raises(g.SQLGroundingError) as caught:g.validate_sql_grounding('SELECT o.segment FROM public.orders o',schema,'postgres')
    assert 'public.customers' in str(caught.value)
    g.validate_sql_grounding('SELECT amount FROM public.orders',schema,'postgres')


@pytest.mark.parametrize('schema',['','not schema','【DB_ID】 public\n【Schema】\n# Table: public.x\n[\n]\n'])
def test_missing_or_incomplete_metadata_is_reported(schema):
    with pytest.raises(g.SQLGroundingError):g.validate_sql_grounding('SELECT 1',schema,'sqlite')


def test_fanout_counterexample_does_not_claim_name_checks_prove_grain():
    # Both SQLs bind correctly; only an independent business reference detects
    # repeated order amounts. This is an explicit limit, not a fake guarantee.
    wrong='SELECT SUM(o.amount) FROM orders o JOIN refunds r ON r.order_id=o.id'
    correct='SELECT SUM(o.amount) FROM orders o WHERE EXISTS(SELECT 1 FROM refunds r WHERE r.order_id=o.id)'
    for sql in [wrong,correct]:g.validate_sql_grounding(sql,DDL,'sqlite')
    db=sqlite3.connect(':memory:')
    try:
        db.executescript(DDL+'INSERT INTO orders VALUES(1,1,100);INSERT INTO refunds VALUES(1,1,5),(2,1,7);')
        assert db.execute(wrong).fetchone()[0]==200
        assert db.execute(correct).fetchone()[0]==100
    finally:db.close()
