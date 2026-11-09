"""Source-backed schema context and conservative checks on question scope.

No business formula is inferred from gold SQL, samples or a model's self-report.
Primary keys describe row grain; foreign keys describe declared links only.
Neither establishes the aggregate a user intended.
"""
import re

import sqlglot
from sqlglot import exp

from apps.db.sql_grounding import SQLGroundingError, catalog_from_schema, validate_sql_grounding


class SQLContractError(SQLGroundingError):
    pass


_RELATIVE = re.compile(
    r'\b(?:today|yesterday|tomorrow|now|current|this|last|next|past|recent)\b'
    r'.{0,18}\b(?:day|week|month|quarter|year|date|time)s?\b|'
    r'\b(?:today|yesterday|tomorrow|now)\b|今天|昨日|昨天|明天|本月|本年|今年|去年|上月|最近|近\d+个?[天月年]|当前|目前', re.I)
_EXPLICIT_TIME = re.compile(
    r'\b(?:19|20)\d{2}\b|\d{1,2}:\d{2}|\d{1,2}[月日]|'
    r'\b(?:january|february|march|april|may|june|july|august|september|october|november|december|'
    r'monday|tuesday|wednesday|thursday|friday|saturday|sunday|q[1-4])\b|'
    r'\b(?:before|after|between|since|until|during|on)\b.{0,25}\b(?:date|time|day|week|month|year)\b', re.I)
_STOP = {'the', 'what', 'which', 'how', 'many', 'with', 'from', 'that', 'and', 'for', 'are', 'have', 'has', 'its', 'was', 'were', 'please', 'list', 'each', 'all', 'who', 'than'}


def uses_relative_time(text):
    return bool(_RELATIVE.search(text or ''))


def needs_semantic_repair_context(feedback):
    # Generic retry text mentions output fields too; inspect the diagnostic
    # prefix rather than a substring anywhere in that appended instruction.
    return feedback.startswith(('字段/CTE','字段校验','基础表不在','联表缺少','问题范围检查'))


def structural_repair_schema(schema):
    # Keep actual fields/comments and original configured links. New declared
    # constraint appendices are unnecessary for a localized syntax repair.
    return re.split(r'【Primary keys】|【Declared foreign keys】',schema,maxsplit=1)[0]


def temporal_filter_requested(question, business_context='', has_history=False):
    # A short follow-up can inherit a time constraint. Do not guess otherwise.
    if has_history:
        return None
    text=(question or '')+'\n'+(business_context or '')
    return bool(uses_relative_time(text) or _EXPLICIT_TIME.search(text))


def _words(text):
    text=re.sub(r'([a-z])([A-Z])', r'\1 \2', text)
    return {word.casefold() for word in re.findall(r'[A-Za-z]{3,}|[\u4e00-\u9fff]+', text) if word.casefold() not in _STOP}


def _mschema_fields(schema):
    fields=[];table=None
    for line in schema.splitlines():
        if line.startswith('# Table: '):
            table=line[9:].split(', ',1)[0].strip()
        elif table and line.startswith('('):
            body=line[1:].rstrip(',').removesuffix(')')
            name,_,detail=body.partition(':')
            depth=0;split=len(detail)
            for i,char in enumerate(detail):
                if char=='(':depth+=1
                elif char==')':depth-=1
                elif char==',' and depth==0:split=i;break
            fields.append({'table':table,'column':name,'type':detail[:split],
                           'description':detail[split+1:].strip()})
    return fields


def schema_semantics(schema, question, dialect=None, descriptions=()):
    catalog=catalog_from_schema(schema,dialect)
    fields=[];grains=[];links=[]
    if '【Schema】' in schema:
        fields=_mschema_fields(schema)
        if '【Primary keys】' in schema:
            for line in schema.split('【Primary keys】',1)[1].splitlines():
                if line.startswith('【'):break
                match=re.fullmatch(r'([\w.]+)\(([\w, ]+)\)',line.strip())
                if match:grains.append({'table':match[1],'one_row_per_primary_key':[x.strip() for x in match[2].split(',')]})
        if '【Foreign keys】' in schema:
            for line in schema.split('【Foreign keys】',1)[1].splitlines():
                if line.startswith('【'):break
                match=re.fullmatch(r'([\w.]+)\s*=\s*([\w.]+)',line.strip())
                if match:links.append({'left':match[1],'right':match[2],'source':'configured_relation','cardinality':'not_supplied'})
        if '【Declared foreign keys】' in schema:
            pairs=[]
            for line in schema.split('【Declared foreign keys】',1)[1].splitlines():
                if line.startswith('【'):break
                match=re.fullmatch(r'([\w.]+)\s*=\s*([\w.]+)',line.strip())
                if match:pairs.append((match[1].rsplit('.',1),match[2].rsplit('.',1)))
            # The text representation lacks constraint IDs: keep pairs advisory,
            # rather than guessing whether several pairs form a composite key.
            for (table,column),(target,target_column) in pairs:
                links.append({'from_table':table,'from_columns':[column],'to_table':target,
                    'to_columns':[target_column],'source':'declared_foreign_key_pair'})
    else:
        for statement in sqlglot.parse(schema,read=dialect):
            definition=statement.this;table=definition.this
            name='.'.join(part for part in [table.db,table.name] if part)
            keys=[]
            for column in definition.find_all(exp.ColumnDef):
                fields.append({'table':name,'column':column.name,'type':column.kind.sql(dialect=dialect),'description':''})
                if any(isinstance(c.kind,exp.PrimaryKeyColumnConstraint) for c in column.constraints):keys.append(column.name)
            for key in definition.find_all(exp.PrimaryKey):keys.extend(x.name for x in key.expressions)
            if keys:grains.append({'table':name,'one_row_per_primary_key':list(dict.fromkeys(keys))})
            for fk in definition.find_all(exp.ForeignKey):
                reference=fk.args.get('reference')
                if reference is None or not isinstance(reference.this,exp.Schema):continue
                target=reference.this
                links.append({'from_table':name,'from_columns':[x.name for x in fk.expressions],
                    'to_table':target.this.sql(dialect=dialect),'to_columns':[x.name for x in target.expressions],
                    'source':'declared_foreign_key','direction':'referencing_rows_to_referenced_key'})
    # Attach descriptions only to real columns. External metadata cannot create fields.
    lookup={(f['table'].split('.')[-1].casefold(),f['column'].casefold()):f for f in fields}
    for item in descriptions:
        field=lookup.get((item['table'].casefold(),item['column'].casefold()))
        if field is not None:
            field['description']=str(item.get('description',''))[:200]
            if item.get('values'):field['values']=str(item['values'])[:240]
    terms=_words(question or '')
    known_grains={g['table']:set(g['one_row_per_primary_key']) for g in grains}
    for link in links:
        if link.get('source')!='declared_foreign_key':continue
        key=known_grains.get(link['from_table'])
        if key and not key.issubset(set(link['from_columns'])):
            link['cardinality']='many_referencing_rows_to_one_referenced_key_possible'
            link['aggregation_risk']='Referenced-table measures may repeat after joining; verify measure grain before aggregation.'
    ranked=[];mentions={}
    for field in fields:
        column_words=_words(field['column']);words=column_words|_words(field.get('description',''))
        score=3*len(terms&column_words)+len(terms&words)
        if terms&column_words:mentions[field['table']+'.'+field['column']]=sorted(terms&column_words)
        description=field.get('description','')
        if description and (_words(description)!=column_words or field.get('values')):
            ranked.append((score,field))
    ranked.sort(key=lambda item:-item[0])
    selected=[];budget=0
    for _,field in ranked:
        size=len(str(field))
        if budget+size>6000:continue
        selected.append(field);budget+=size
    return {'row_grains':grains,'relationships':links,'mentioned_fields':dict(list(mentions.items())[:20]),
            'field_definitions':selected,'metric_definitions':'Only explicit business rules apply; no aggregate formula inferred from column names.'}


def question_contract(question, business_context='', has_history=False):
    return {'temporal_filter_requested':temporal_filter_requested(question,business_context,has_history),
            'explicit_distinct_word':bool(re.search(r'\b(?:distinct|disparate|unique|different)\b|去重|不重复|各不相同',question or '',re.I)),
            'scope_rule':'No calendar predicate unless specified by the question, business rules or inherited context. Monthly/yearly grain alone is not a current-period filter.',
            'grain_rule':'Resolve entity grain and output grain separately. Aggregate before taking an extremum only when the requested measure requires it. Preserve denominator and requested columns.'}


def propose_dimension_join(sql, schema, dialect=None):
    """Advisory draft for one missing dimension on a declared many-to-one link.

    Refuse derived scopes, existing joins, stars, multiple destinations, missing
    key proofs and guessed relationships. LEFT JOIN preserves nullable source
    keys; the referenced primary key guarantees at most one matching row.
    The caller must never execute this draft without the normal model/check path.
    """
    try:
        tree=sqlglot.parse_one(sql,read=dialect)
        if not isinstance(tree,exp.Select) or tree.args.get('with_') or tree.args.get('joins'):return None
        if len(list(tree.find_all(exp.Select)))!=1:return None
        if any(isinstance(e,exp.Star) or isinstance(e,exp.Column) and e.is_star for e in tree.expressions):return None
        source=tree.args.get('from_')
        if source is None or not isinstance(source.this,exp.Table):return None
        table=source.this;alias=table.alias_or_name
        catalog=catalog_from_schema(schema,dialect)
        source_key=(table.db or catalog.default_db,table.name)
        # Case folding is valid for SQLite; preserve PostgreSQL identifier case.
        equal=lambda a,b:a.casefold()==b.casefold() if dialect=='sqlite' else a==b
        actual=next((key for key in catalog.tables if equal(key[0],source_key[0]) and equal(key[1],source_key[1])),None)
        if actual is None:return None
        columns=list(tree.find_all(exp.Column));known=catalog.tables[actual]
        missing=[c for c in columns if not c.is_star and not any(equal(c.name,k) for k in known) and (not c.table or equal(c.table,alias))]
        if not missing:return None
        # Output aliases referenced by GROUP/ORDER are not missing base fields.
        outputs={e.alias for e in tree.expressions if e.alias}
        if any(c.name in outputs for c in missing):return None
        facts=schema_semantics(schema,'',dialect)
        keys={g['table'].split('.')[-1]:g['one_row_per_primary_key'] for g in facts['row_grains']}
        candidates=[]
        for link in facts['relationships']:
            if link.get('source') not in {'declared_foreign_key','declared_foreign_key_pair'}:continue
            if not equal(link['from_table'].split('.')[-1],actual[1]):continue
            target_relation=sqlglot.parse_one('SELECT 1 FROM '+link['to_table'],read=dialect).args['from_'].this
            if not isinstance(target_relation,exp.Table):continue
            if target_relation.db and not equal(target_relation.db,actual[0]):continue
            target_name=target_relation.name
            target=next((k for k in catalog.tables if equal(k[0],actual[0]) and equal(k[1],target_name)),None)
            if target is None:continue
            primary=next((v for k,v in keys.items() if equal(k,target[1])),None)
            if primary is None or len(primary)!=len(link['to_columns']) or not all(equal(a,b) for a,b in zip(primary,link['to_columns'])):continue
            if not all(any(equal(c.name,k) for k in catalog.tables[target]) for c in missing):continue
            candidates.append((target,link))
        if len(candidates)!=1:return None
        target,link=candidates[0];dimension='linked_dimension' if alias!='linked_dimension' else 'linked_dimension_1'
        for column in columns:
            if column in missing:
                actual_name=next(k for k in catalog.tables[target] if equal(k,column.name))
                column.set('this',exp.to_identifier(actual_name,quoted=True));column.set('table',exp.to_identifier(dimension))
            elif not column.table and not column.is_star and any(equal(column.name,k) for k in known):
                column.set('table',exp.to_identifier(alias))
        conditions=[exp.EQ(this=exp.column(a,table=alias,quoted=True),expression=exp.column(b,table=dimension,quoted=True))
                    for a,b in zip(link['from_columns'],link['to_columns'])]
        join_table=exp.Table(this=exp.to_identifier(target[1],quoted=True),db=exp.to_identifier(target[0],quoted=True),
                             alias=exp.TableAlias(this=exp.to_identifier(dimension)))
        tree.set('joins',[exp.Join(this=join_table,side='LEFT',on=exp.and_(*conditions))])
        proposal=tree.sql(dialect=dialect)
        validate_sql_grounding(proposal,schema,dialect)
        return proposal
    except (sqlglot.errors.ParseError,sqlglot.errors.TokenError,sqlglot.errors.OptimizeError,SQLGroundingError):
        # Optional proposal unavailable; caller retains the original failure.
        return None


def validate_sql_contract(sql, schema, question, dialect=None, business_context='', has_history=False):
    if temporal_filter_requested(question,business_context,has_history) is not False:return
    fields=_mschema_fields(schema) if '【Schema】' in schema else [
        {'column':column.name,'type':column.kind.sql(dialect=dialect)}
        for statement in sqlglot.parse(schema,read=dialect) for column in statement.find_all(exp.ColumnDef)]
    temporal={f['column'].casefold() for f in fields if re.search(r'date|time',f['type'],re.I) or f['column'].casefold() in {'date','time','year','month','yearmonth','datetime','timestamp'}}
    tree=sqlglot.parse_one(sql,read=dialect)
    for predicate in tree.find_all(exp.Predicate):
        if not isinstance(predicate,(exp.EQ,exp.NEQ,exp.GT,exp.GTE,exp.LT,exp.LTE,exp.Between,exp.In)):continue
        if any(isinstance(node,exp.Query) for node in predicate.iter_expressions()):continue
        if not predicate.find_ancestor(exp.Where,exp.Having,exp.Join):continue
        columns=[c for c in predicate.find_all(exp.Column) if c.name.casefold() in temporal]
        literals=[v.this for v in predicate.find_all(exp.Literal)]
        calendar=any(re.fullmatch(r'(?:19|20)\d{2}(?:[-/]?\d{2}){0,2}(?:[ T].*)?|\d{1,2}:\d{2}(?::\d{2})?',v) for v in literals)
        if columns and calendar:
            raise SQLContractError('问题范围检查：问题和业务规则没有指定日历时间筛选，但 SQL 增加了：'+predicate.sql(dialect=dialect)+
                '。月度/年度指标粒度不等于本月/本年范围。删除未要求的时间条件，保留真实业务筛选、字段与关联；不能另猜一个年份。')
