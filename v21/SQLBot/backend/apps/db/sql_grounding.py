"""Schema binding checks on a copy of SQL. Never rewrite executed SQL.

This validates names and missing join predicates, not business equivalence,
join cardinality, functional dependencies or whether a valid field is intended.
"""
import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.dialects import Dialect
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.schema import MappingSchema


class SQLGroundingError(ValueError):
    pass


@dataclass
class Catalog:
    tables: dict
    default_db: str

    def mapping(self, dialect):
        normalized={}
        normalize=Dialect.get_or_raise(dialect).normalize_identifier
        for (db,table),columns in self.tables.items():
            db=normalize(exp.to_identifier(db,quoted=True)).name
            table=normalize(exp.to_identifier(table,quoted=True)).name
            normalized.setdefault(db,{})[table]={normalize(exp.to_identifier(c,quoted=True)).name:'UNKNOWN' for c in columns}
        return MappingSchema(normalized,dialect=dialect,normalize=False)


def catalog_from_schema(schema, dialect=None):
    if isinstance(schema,Catalog):return schema
    if not isinstance(schema,str) or not schema.strip():
        raise SQLGroundingError('缺少可验证的字段结构，不能确认字段归属。')
    tables={}
    if '【Schema】' in schema:
        db_match=re.search(r'^【DB_ID】\s*(.+)$',schema,re.M)
        if not db_match:raise SQLGroundingError('M-Schema 缺少数据库/模式标识。')
        default=db_match[1].strip()
        current=None
        for line in schema.splitlines():
            if line.startswith('# Table: '):
                name=line[len('# Table: '):].split(', ',1)[0].strip()
                db,_,table=name.rpartition('.')
                current=(db or default,table or name)
                if current in tables:raise SQLGroundingError('结构内存在重复表标识，不能确定字段归属。')
                tables[current]={}
            elif current is not None and line.startswith('('):
                field,separator,_=line[1:].partition(':')
                if not separator or not field:raise SQLGroundingError('字段结构格式无法解析。')
                tables[current][field]='UNKNOWN'
    else:
        default='main' if dialect=='sqlite' else 'public'
        try:
            for statement in sqlglot.parse(schema,read=dialect):
                if not isinstance(statement,exp.Create) or not isinstance(statement.this,exp.Schema):
                    raise SQLGroundingError('字段结构只接受完整 CREATE TABLE 定义或 M-Schema。')
                definition=statement.this;table=definition.this
                columns={column.name:'UNKNOWN' for column in definition.expressions if isinstance(column,exp.ColumnDef)}
                key=(table.db or default,table.name)
                if key in tables:raise SQLGroundingError('结构内存在重复表标识。')
                tables[key]=columns
        except (sqlglot.errors.ParseError,sqlglot.errors.TokenError) as error:
            raise SQLGroundingError('提供的字段结构无法解析。') from error
    if not tables or any(not columns for columns in tables.values()):
        raise SQLGroundingError('字段结构不完整，不能验证字段归属。')
    return Catalog(tables,default)


def _ownership_hint(tree,catalog):
    names=list(dict.fromkeys(column.name for column in tree.find_all(exp.Column)))[:12]
    hints=[]
    for name in names:
        owners=[f'{db}.{table}' for (db,table),columns in catalog.tables.items() if name.casefold() in {c.casefold() for c in columns}]
        if owners:hints.append(f'{name}: '+', '.join(owners[:6]))
    return '\n字段所属基础表（不是自动关联建议）：\n'+'\n'.join(hints) if hints else ''


def _sqlite_natural_columns(source, mapping, default_db):
    if isinstance(source, Scope) and isinstance(source.expression, exp.Select):
        # Use projected names, including a CTE's explicit column aliases.
        # Only a lone unmodified * on one base table can inherit all names.
        outputs = source.expression.selects
        if (len(outputs) == 1 and isinstance(outputs[0], exp.Star) and not any(outputs[0].args.values())
                and not source.outer_columns and len(source.selected_sources) == 1):
            _, source = next(iter(source.selected_sources.values()))
        elif all(isinstance(item, (exp.Column, exp.Alias)) and not item.is_star for item in outputs):
            names = source.outer_columns or [item.output_name for item in outputs]
            if len(names) == len(outputs) == len(set(names)) and all(names):
                return names
    if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
        table = source.copy()
        if not table.db:
            table.set('db', exp.to_identifier(default_db))
        return mapping.column_names(table)
    return None


def _bind_sqlite_natural_joins(tree, mapping, default_db):
    """Expose SQLite's implicit USING keys to SQLGlot on the validation copy."""
    normalize_identifiers(tree, dialect='sqlite')
    for scope in traverse_scope(tree):
        select = scope.expression
        joins = select.args.get('joins') or []
        natural = [join for join in joins if join.method == 'NATURAL']
        if not natural:
            continue
        if any(join.args.get('on') is not None or join.args.get('using') for join in natural):
            raise SQLGroundingError('SQLite 的 NATURAL JOIN 不能同时指定 ON 或 USING。')
        first = select.args.get('from_')
        if not first:
            continue
        inputs = [first.this, *(join.this for join in joins)]
        columns = [_sqlite_natural_columns(scope.sources.get(node.alias_or_name), mapping, default_db)
                   for node in inputs]
        if not all(columns):
            continue
        # SQLGlot can replace every bare USING key in a scope with COALESCE.
        # An ON join still contributes a separate column, even if a later
        # natural join merges its right-hand key with one of the left keys.
        left = set(columns[0])
        ambiguous = set()
        for join, right in zip(joins, columns[1:]):
            if join.method == 'NATURAL':
                shared = [exp.to_identifier(name, quoted=True) for name in right if name in left]
                if not shared:
                    raise SQLGroundingError('NATURAL JOIN 没有公共字段，确需笛卡尔积时使用显式 CROSS JOIN。')
                join.set('method', None)
                join.set('using', shared)
            else:
                using = {key.name for key in join.args.get('using') or []}
                ambiguous.update(left.intersection(right) - using)
            left.update(right)
        if ambiguous:
            for column in scope.columns:
                if not column.table and column.name in ambiguous:
                    raise sqlglot.errors.OptimizeError(f"Ambiguous column '{column.name}'")


def _validate_join_predicates(tree):
    for scope in traverse_scope(tree):
        select=scope.expression
        if not isinstance(select,exp.Select):continue
        where=select.args.get('where')
        for join in select.args.get('joins',[]):
            on=join.args.get('on')
            real_on=on is not None and not (isinstance(on,exp.Boolean) and on.this is True)
            if join.meta.get('explicit_cartesian') or join.method.upper()=='NATURAL' or real_on or join.args.get('using'):
                continue
            alias=join.this.alias_or_name
            # Preserve legitimate old-style joins whose relation is in WHERE.
            linked=False
            if where is not None:
                for predicate in where.find_all(exp.Predicate):
                    refs={c.table for c in predicate.find_all(exp.Column) if c.table}
                    if alias in refs and len(refs)>1:linked=True;break
            if not linked:
                raise SQLGroundingError('联表缺少 ON/USING 或 WHERE 中的关联条件；不能无声生成笛卡尔积。确需笛卡尔积时使用显式 CROSS JOIN。')


def validate_sql_grounding(sql,schema,dialect=None):
    catalog=catalog_from_schema(schema,dialect)
    try:
        statements=[statement for statement in sqlglot.parse(sql,read=dialect) if statement is not None]
        if len(statements)!=1 or not isinstance(statements[0],exp.Query):
            raise SQLGroundingError('字段校验只接受一条完整 SELECT/WITH 查询。')
        tree=statements[0]
    except (sqlglot.errors.ParseError,sqlglot.errors.TokenError) as error:
        raise SQLGroundingError('字段校验前 SQL 解析失败。') from error
    try:
        if dialect in ('postgres','postgresql'):
            for comparison in tree.find_all(exp.Predicate):
                if not isinstance(comparison,(exp.EQ,exp.NEQ,exp.GT,exp.GTE,exp.LT,exp.LTE)):continue
                left,right=comparison.this,comparison.expression
                for timestamp,literal in [(left,right),(right,left)]:
                    if isinstance(timestamp,(exp.TimestampTrunc,exp.DateTrunc)) and isinstance(literal,exp.Literal) and literal.is_string and re.fullmatch(r'\d{4}-\d{2}',literal.this):
                        raise SQLGroundingError('PostgreSQL 的日期/时间截断结果不能与不完整 YYYY-MM 日期直接比较；使用完整可解析日期或半开区间。若字段是 TEXT 年月，保留其文本格式，不要盲目转换。')
        validation = tree.copy()
        has_natural = False
        for join in validation.find_all(exp.Join):
            join.meta['explicit_cartesian']=join.kind.upper()=='CROSS'
            has_natural = has_natural or join.method == 'NATURAL'
        mapping=catalog.mapping(dialect)
        if dialect == 'sqlite' and has_natural:
            _bind_sqlite_natural_joins(validation, mapping, catalog.default_db)
        bound=qualify(validation,dialect=dialect,schema=mapping,db=catalog.default_db,
                      infer_schema=False,validate_qualify_columns=True)
        for scope in traverse_scope(bound):
            for _,source in scope.selected_sources.values():
                if isinstance(source,exp.Table) and isinstance(source.this,exp.Identifier) and mapping.find(source,raise_on_missing=False) is None:
                    raise SQLGroundingError(f'基础表不在提供的结构内：{source.sql(dialect=dialect)}')
        _validate_join_predicates(bound)
    except sqlglot.errors.OptimizeError as error:
        detail=re.sub(r'\x1b\[[0-9;]*m','',str(error))[:600]
        raise SQLGroundingError('字段/CTE 输出绑定失败：'+detail+_ownership_hint(tree,catalog)+
            '\n按实际字段所属表补齐关联，不要在明细或 CTE 中编造维度字段；保留原统计对象、筛选、分母和粒度。') from error
