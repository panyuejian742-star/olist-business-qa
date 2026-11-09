"""Conservative checks for two known SQL correctness hazards.

These checks never rewrite SQL and do not replace authorization or read-only
validation. Rejection means that correctness needs clarification, not that the
query is necessarily invalid for every possible schema.
"""

import json
import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope


SQL_RELIABILITY_GUIDANCE = '''
<sql-reliability-rules>
生成前自检（下面的表列名只是通用结构示例，必须替换为实际 schema，不能照抄）：
1. 别名只使用 t0、t1、t2 等安全名称，禁止使用 or、and、order 等 SQL 保留字。
2. 时间条件只绑定用户明确指定的对象，不可擅自给关联明细增加时间限制。
“某月的主记录从未有关联明细”表示该月主记录在全部历史中不存在匹配明细，主记录月份不限制明细日期。
只有用户明确限定明细时间时才过滤明细日期。指定年月的对象必须使用含年份的完整日期范围，不能只筛选月份。
3. 一对多明细须先按连接键汇总，再连接主表，不能重复累计主表金额，也不能嵌套聚合。
通用结构：WITH agg_detail AS (SELECT k, SUM(detail_value) AS total FROM detail_table GROUP BY k)
SELECT t0.group_key, SUM(t0.base_value - COALESCE(t1.total, 0))
FROM base_table t0 LEFT JOIN agg_detail t1 ON t1.k=t0.k GROUP BY t0.group_key。
4. “没有/从未发生关联明细”表示不存在匹配行，优先用相关 NOT EXISTS，避免 NULL 污染 NOT IN。
通用结构：SELECT COUNT(t0.k) FROM base_table t0 WHERE NOT EXISTS
(SELECT 1 FROM detail_table t1 WHERE t1.k=t0.k)。保留原聚合口径、所有筛选和输出格式要求。
</sql-reliability-rules>'''

SQL_REPAIR_SYSTEM = '''你是只读 SQL 局部修复器。根据给定 schema、原问题、原回答和校验反馈修复 SQL。
只处理校验指出的问题；字段必须属于引用的表或 CTE 输出，不要通过改名掩盖缺失关联。
如有 AST 草案，核对语义后局部采用。保留原统计对象、筛选、日期归属、分母、单位和结果粒度。
仅输出一个合法 JSON 对象，不输出解释或 Markdown。SQL 字符串内换行必须正确转义。
格式：{"success":true,"sql":"完整SQL","tables":["实际基础表名"],"chart-type":"保留原类型","brief":"标题"}。
无法安全修复时返回 {"success":false,"message":"具体原因"}。只允许 SELECT/WITH 查询。'''

SQL_GROUNDING_GUIDANCE = '''
<query-contract>
Use columns from their actual tables/CTE outputs and their documented meaning; do not substitute a different concept.
Join on actual relationship keys. Preserve the requested result grain, filters, time scope, denominator and units.
Do not add aggregation, pre-aggregation, dimensions, rounding or percentage formatting merely for a chart or an example.
Return only the required JSON protocol.
</query-contract>'''

SQL_GENERATION_SYSTEM = '''你是只读 SQL 生成器。使用给定数据库方言、真实字段定义和业务上下文回答用户问题。
先确定统计对象、输出维度、筛选、时间范围、指标及分母；只输出用户要求的粒度，不为图表增添维度或改成 SUM。
字段含义和所属表必须正确；同类型但不同含义的字段不可互换。必要时通过实际关联键连接相应的表。
DATE/TIMESTAMP 条件须使用完整可解析的日期或半开区间；TEXT 年月按其实际格式筛选，不能盲目当日期转换。
空值、去重、关联明细范围按问题含义处理；不要套用固定 CTE、预聚合或反连接样例。
只能生成一条 SELECT/WITH。未指定数量时按 row_limit 限制最外层结果；用户指定数量时按其要求，不能把限制下推到计算明细。
图表默认 table；仅有可用分类/时间维度时才选 column/bar/line/pie，单值指标用 table。
标识符保持真实拼写并按数据库方言引用。比例默认返回数值，除非明确要求格式化。
仅返回合法 JSON：{"success":true,"sql":"完整SQL","tables":["基础表名，排除CTE名"],"chart-type":"table","brief":"按用户语言的简短标题"}。
不能回答时返回 {"success":false,"message":"具体缺失或歧义"}。禁止 Markdown 和解释。'''


class SQLReliabilityError(ValueError):
    """A query requires regeneration before it can be executed."""

    def __init__(self, message, suggested_subquery=None, suggested_sql=None):
        super().__init__(message)
        self.suggested_subquery = suggested_subquery
        self.suggested_sql = suggested_sql


def sql_conversation_history(messages):
    """Keep business turns; omit repair instructions and repeated guidance."""
    history = []
    for message in messages:
        if message.get('sqlbot_system') is True:
            continue
        item = dict(message)
        if item.get('type') == 'human' and isinstance(item.get('content'), str):
            item['content'] = item['content'].removesuffix('\n' + SQL_RELIABILITY_GUIDANCE)
            item['content'] = item['content'].removesuffix('\n' + SQL_GROUNDING_GUIDANCE)
        history.append(item)
    return history


def normalize_sql_answer(answer: str) -> str:
    """Recover only literal LF/CR/TAB in strings of a complete JSON object.

    Never infer missing keys, quotes, SQL, or values. Keep the raw generation in
    the existing model log; this representation is only used by the parser.
    """
    body = answer.strip()
    if body.startswith('```json\n') and body.endswith('```'):
        body = body[8:-3].strip()
    try:
        json.loads(body)
        return answer  # Preserve the normal path exactly.
    except (ValueError, TypeError):
        pass
    if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', body):
        return answer

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Ambiguous duplicate key')
            result[key] = value
        return result

    try:
        data = json.loads(body, strict=False, object_pairs_hook=unique_keys)
        if not isinstance(data, dict) or not isinstance(data.get('success'), bool):
            return answer
        if data['success'] and not isinstance(data.get('sql'), str):
            return answer
        return json.dumps(data, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError):
        return answer


def _same_level_nodes(expression):
    for child in expression.iter_expressions():
        if isinstance(child, exp.Query):
            continue
        yield child
        yield from _same_level_nodes(child)


def _is_window_aggregate(aggregate):
    parent = aggregate.parent
    while isinstance(parent, (exp.Filter, exp.WithinGroup)):
        parent = parent.parent
    return isinstance(parent, exp.Window)


def _and_terms(expression):
    while isinstance(expression, exp.Paren):
        expression = expression.this
    if isinstance(expression, exp.And):
        yield from _and_terms(expression.this)
        yield from _and_terms(expression.expression)
    else:
        yield expression


def _rhs_excludes_null(query, scopes=None, seen=None):
    """Prove a mandatory null filter, possibly through simple projections.

    Do not infer nullability from column names, samples, joins, OR conditions,
    or a filter on just one arm of a set operation.
    """
    select = query.this if isinstance(query, exp.Subquery) else query
    if not isinstance(select, exp.Select) or len(select.expressions) != 1:
        return False
    seen = set() if seen is None else seen
    if id(select) in seen:
        return False
    seen = seen | {id(select)}
    column = select.expressions[0]
    if isinstance(column, exp.Alias):
        column = column.this
    if not isinstance(column, exp.Column) or column.is_star:
        return False
    where = select.args.get('where')
    for term in _and_terms(where.this) if where is not None else []:
        check = None
        if isinstance(term, exp.Not) and isinstance(term.this, exp.Is):
            check = term.this
            if check.args.get('negate'):
                check = None  # NOT (x IS NOT NULL) admits nulls.
        elif isinstance(term, exp.Is) and term.args.get('negate'):
            check = term
        if check is not None and check.this == column and isinstance(check.expression, exp.Null):
            return True
    # Use lexical scope resolution, never a global CTE-name dictionary: nested
    # CTEs may shadow one another. Joins can reintroduce NULL via null extension.
    scope = (scopes or {}).get(id(select))
    if scope is None or select.args.get('joins'):
        return False
    try:
        sources = scope.selected_sources
    except sqlglot.errors.OptimizeError:
        return False
    if len(sources) != 1:
        return False
    alias, (_, source) = next(iter(sources.items()))
    if not isinstance(source, Scope) or source.outer_columns:
        return False
    if column.table and column.table != alias:
        return False
    inner = source.expression
    if not isinstance(inner, exp.Select) or len(inner.expressions) != 1:
        return False
    if column.name != inner.expressions[0].alias_or_name:
        return False
    return _rhs_excludes_null(inner, scopes, seen)


def _null_filter_candidate(query, dialect):
    select = query.this
    if not isinstance(select, exp.Select) or len(select.expressions) != 1:
        return None
    column = select.expressions[0]
    if isinstance(column, exp.Alias):
        column = column.this
    if not isinstance(column, exp.Column) or column.is_star:
        return None
    condition = exp.Not(this=exp.Is(this=column.copy(), expression=exp.Null()))
    return select.where(condition, copy=True).sql(dialect=dialect)


def validate_sql_reliability(sql: str, dialect: str = None) -> None:
    """Reject hazardous SQL; leave accepted SQL byte-for-byte unchanged."""
    try:
        statements = sqlglot.parse(sql, dialect=dialect)
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError) as error:
        detail = re.sub(r'\x1b\[[0-9;]*m', '', str(error))[:600]
        raise SQLReliabilityError(
            'SQL语法解析失败：请按实际数据库方言重新生成 SQL，检查别名是否使用了 '
            f'or、and、order 等保留字，并遵守前述可靠性规则。解析信息：{detail}') from error
    for statement in statements:
        if statement is None:
            continue
        for aggregate in statement.find_all(exp.AggFunc):
            # SUM(SUM(x)) OVER (...) is valid: its outer SUM is a window op.
            if _is_window_aggregate(aggregate):
                continue
            if any(isinstance(node, (exp.AggFunc, exp.Window))
                   for node in _same_level_nodes(aggregate)):
                raise SQLReliabilityError(
                    'SQL可靠性检查：同一查询层存在嵌套聚合。非法片段：'
                    f'{aggregate.sql(dialect=dialect)}\n'
                    '把内层明细聚合单独移到只读明细表的子查询，再按原关联键连接；'
                    '不要仅把整个非法表达式搬入 CTE，也不要用窗口函数掩盖嵌套。'
                    '下面只是两层聚合的结构示例，名称须按实际 schema 替换，不能直接照抄：\n'
                    'WITH detail_totals AS (SELECT parent_key, SUM(value) AS total '
                    'FROM detail_table GROUP BY parent_key)\n'
                    'SELECT d.category, SUM(b.base_value - COALESCE(a.total, 0)) '
                    'FROM base_table b JOIN dimension_table d ON b.dimension_key=d.dimension_key '
                    'LEFT JOIN detail_totals a ON b.parent_key=a.parent_key '
                    'WHERE <原主表筛选> GROUP BY d.category。\n'
                    '保留每条原 JOIN 的键对应关系，不能把不同含义的主键互相连接；'
                    '保留原问题的主表筛选、完整日期范围、明细范围和统计粒度。')
        scopes = None
        for negation in statement.find_all(exp.Not):
            condition = negation.this
            while isinstance(condition, exp.Paren):
                condition = condition.this
            if not isinstance(condition, exp.In):
                continue
            query = condition.args.get('query')
            if query is not None and scopes is None:
                scopes = {id(scope.expression): scope for scope in traverse_scope(statement)}
            if query is not None and not _rhs_excludes_null(query, scopes):
                candidate = _null_filter_candidate(query, dialect)
                full_candidate = None
                if candidate:
                    # This is a proposal only. The input string is untouched;
                    # parsing, authorization and read-only checks run on the
                    # model's new response, never directly on this proposal.
                    replacement = query.copy()
                    replacement.set('this', sqlglot.parse_one(candidate, dialect=dialect))
                    query.replace(replacement)
                    full_candidate = statement.sql(dialect=dialect)
                candidate_hint = (
                    '\nAST 已从当前 SQL 提取真实输出列，生成仅添加非空条件的候选子查询：\n'
                    f'{candidate}\n'
                    '请核对原问题语义后，仅用此候选替换原 NOT IN 括号内的子查询；'
                    '外层 SQL 和 CTE 保持不变。不能改成日期列的非空检查，返回完整原格式 JSON。\n'
                    f'同一 AST 的完整修复草案（只新增这个键的非空条件）：\n{full_candidate}'
                ) if candidate else ''
                raise SQLReliabilityError(
                    'SQL可靠性检查：NOT IN 子查询未明确排除 NULL，可能导致无声错算。'
                    '如果原问题是排除匹配记录，优先做最小修复：保留 NOT IN 和左侧表达式，'
                    '直接在 NOT IN 括号内部的 SELECT 子查询里，对它选出的同一列加 IS NOT NULL。'
                    '通用结构：left_key NOT IN (SELECT detail_key FROM detail_table '
                    'WHERE detail_key IS NOT NULL)。如已有 WHERE，用 AND 追加该条件。'
                    '必须在这个直接子查询里显式过滤，不能只放在被引用的 CTE 中。'
                    '不要改变为 x NOT EXISTS 这种错误语法，也不要仅替换运算符。'
                    '保留原 COUNT(列)/COUNT(*) 和左侧空值口径；若确实不明确则说明原因。'
                    '“从未有关联明细”是全历史排除匹配，不要给明细额外加月份限制。'
                    '只保留原问题明确要求的筛选条件。' + candidate_hint,
                    suggested_subquery=candidate, suggested_sql=full_candidate)


def repair_feedback(error: SQLReliabilityError) -> str:
    return (
        f'{error}\n这是执行前的检查结果，尚未执行 SQL。最多修复一次。'
        '请重新生成完整的原格式 JSON，保留原用户问题、输出字段和图表要求；'
        '不要返回解释文字。无法确定口径时按原协议返回 success=false 并说明原因。'
    )
