"""Bounded business metrics: the model selects a plan, never SQL identifiers.

Bindings are explicit per workspace/datasource and disabled by default. Formulae
come from a versioned, trusted profile; all values still come from database SQL.
"""
import datetime as dt
import json
import os
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import sqlglot
from sqlglot import exp


class MetricPlanError(ValueError):
    pass


def _facts():
    from apps.db import fact_metrics
    return fact_metrics


def bound_profile(oid, dsid):
    try:
        bindings=json.loads(os.environ.get('SQLBOT_METRIC_BINDINGS','{}'),object_pairs_hook=_unique_plan_fields)
        if not isinstance(bindings,dict):
            raise MetricPlanError('指标绑定需要工作空间与数据源的映射。')
        key=f'{oid}:{dsid}'
        if key not in bindings:
            return None
        name=bindings[key]
        if not isinstance(name,str) or not re.fullmatch('[a-z][a-z0-9_-]{0,55}',name):
            raise MetricPlanError('业务指标绑定名称不合法。')
        filename='olist.json' if name=='olist-v1' else name+'.json'
        path=Path(__file__).resolve().parents[2]/'business_profiles'/filename
        profile=json.loads(path.read_text(encoding='utf-8'),object_pairs_hook=_unique_plan_fields)
        cat=profile['metric_catalog']
        if cat['id']!=name:
            raise MetricPlanError('业务指标绑定与已部署配置不一致。')
        return cat if name=='olist-v1' else _facts().validate(cat)
    except MetricPlanError:
        raise
    except (ValueError,KeyError,TypeError,AttributeError,OSError) as error:
        raise MetricPlanError('无法加载已绑定的业务指标配置。') from error


def configure_metric_transaction(connection):
    """Set transaction-local PostgreSQL limits. Respect stricter role defaults."""
    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
    connection.exec_driver_sql("""
        SELECT set_config(name,
            LEAST(NULLIF(setting::integer, 0),
                  CASE name WHEN 'lock_timeout' THEN 2000 ELSE 15000 END)::text || 'ms', true)
        FROM pg_settings WHERE name IN ('statement_timeout', 'lock_timeout')
    """).close()


def limited_metric_rows(result):
    rows=result.fetchmany(1001)
    if len(rows)>1000:
        raise MetricPlanError('汇总结果超过1000行，请缩小范围或指定排名。')
    return rows


def _calendar_period(text):
    """Resolve the documented calendar grammar without asking a model for dates."""
    if re.search(r'\d{1,2}月\s*\d{1,2}[日号]|\d{4}-\d{2}-\d{2}',text):
        raise MetricPlanError('当前指标层按自然月、季度、半年和年度定义；日级口径需先明确。')
    years=re.findall(r'((?:19|20)\d{2})\s*年',text)
    iso=list(re.finditer(r'(?<!\d)((?:19|20)\d{2})-(0[1-9]|1[0-2])(?![\d-])',text))
    if re.search(r'(?:19|20)\d{2}-\d{2}',text) and not iso:raise MetricPlanError('月份无效或日期格式不受支持。')
    if not years and not iso and re.search(r'季度|[上下]半年', text):
        raise MetricPlanError('季度或半年缺少年份，请指明统计年份。')
    if len(re.findall(r'第?[一二三四1-4]季度',text))>1 or ('上半年' in text and '下半年' in text):raise MetricPlanError('请明确一个季度或半年范围。')
    if len(set(years))>1 or len(iso)>1:raise MetricPlanError('请明确一个连续的时间范围。')
    if iso:
        _check_date_coverage(text, iso[0].start(), iso[0].end())
        year,month=map(int,iso[0].groups());length=1
    elif years:
        year=int(years[0]);quarter=re.search(r'第?([一二三四1-4])季度',text)
        month_match=re.search(r'\d{4}\s*年\s*(\d{1,2})\s*月',text)
        if quarter:month=1+3*({'一':1,'二':2,'三':3,'四':4}.get(quarter[1],int(quarter[1]) if quarter[1].isdigit() else 0)-1);length=3
        elif '上半年' in text:month=1;length=6
        elif '下半年' in text:month=7;length=6
        elif month_match:month=int(month_match[1]);length=1
        # A month column is a dimension, not a second period. Preserve
        # unresolved date fragments such as an isolated "3月份" or "上月".
        elif '月' in re.sub(r'(?<![0-9一二三四五六七八九十上下本当个])(?:(?:下单|订购|送达|签收|收货|到货)月份?|月份)|(?:按|每|逐|各)月(?!份)', '', _RANKED_DIMENSION.sub(' ',text)):
            raise MetricPlanError('无法确认月份范围，请使用明确的年月。')
        else:month=1;length=12
        months = re.findall(r'(?<!\d)\d{1,2}\s*月', _RECENT_MONTHS.sub(' ', text))
        if len(months)>1 or (months and length in (3,6)):
            raise MetricPlanError('存在多个时间对象，请明确统计范围和日期归属。')
    else:return None
    try:start=dt.date(year,month,1)
    except ValueError as error:raise MetricPlanError('月份或年份无效。') from error
    ordinal=year*12+month-1+length;end=dt.date(ordinal//12,ordinal%12+1,1)
    return [start.strftime('%Y-%m'),end.strftime('%Y-%m')]


def _month_shift(value, offset):
    year,month=map(int,value[:7].split('-'));index=year*12+month-1+offset
    try:return dt.date(index//12,index%12+1,1).strftime('%Y-%m')
    except ValueError as error:raise MetricPlanError('日期范围无效。') from error


_DAY_DATE = re.compile(
    r'(?<!\d)(?:(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]|'
    r'(?:19|20)\d{2}-\d{1,2}-\d{1,2}(?![\d-]))'
)
_SHORT_DAY = re.compile(r'(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*[日号]')
_DATE_FRAGMENT = r'(?:(?:19|20)\d{2}\s*年|(?:19|20)\d{2}-\d{1,2}|(?<!\d)\d{1,2}\s*[月日号]|[上下]半年|第?[一二三四1-4]季度)'
_RANGE_CONNECTOR = r'(?:至|到|~|～|—|–)'
_RECENT_MONTHS = re.compile(r'最近([一二两三四五六七八九十\d]+)个?月')
_RELATIVE_MONTH = re.compile(
    r'(?P<previous>(?:上\s*(?:一\s*)?|(?:再\s*)?往?前\s*一\s*)个?\s*月)'
    r'|(?P<following>(?:下\s*(?:一\s*)?|(?:再\s*)?往?后\s*一\s*)个?\s*月|[次翌]\s*月)'
    r'|(?P<prior_year>(?:去年|上年)(?:同期|同月))'
)
_MONTH_TURN = re.compile(
    r'\s*(?P<cue>那(?:么)?[，,\s]*)?(?P<change>换成|改成|改为|换到|改到|改看|改查|切换到)?\s*'
    r'(?:(?P<explicit>(?:19|20)\d{2}(?:\s*年\s*\d{1,2}\s*月|-\d{2}(?![\d-])))'
    r'|(?P<same_year>同年\s*)?(?P<number>\d{1,2})\s*月|' + _RELATIVE_MONTH.pattern + r')份?'
    r'(?P<tail>[^。？！?!]*?)(?P<again>呢)?\s*[。？！?!]?\s*'
)
_MONTH_REGION = re.compile(
    r'[，,\s]*的?(?:换成|改为|改成|换到|改到|只看|改看)?\s*'
    r'(?:(?:排除\s*)?[A-Za-z]{2}\s*州|(?:所有|全部|不限|不限定|不限制)(?:客户)?州)'
    r'的?[，,\s]*'
)
_REGION_ONLY = re.compile(r'\s*(?:那(?:么)?)?' + _MONTH_REGION.pattern + r'呢?\s*[。？！?!]?\s*')
_MONTH_COMPARISON = re.compile(
    r'增长|增幅|涨幅|降幅|下降|相比|相较|对比|比较|(?:差|多|少|增加|减少)了?多少'
    r'|变化|变动|增减|差额|占比|(?:比|较)(?:上|下|去年)|(?:怎么|如何)变|变[多少]'
)
_ALL_HISTORY = re.compile(r'全部历史|全历史|所有历史')
# A conversational reference to the data needs a coverage predicate.
# Keep bare "from start to finish" and ordinary business objects out.
_SNAPSHOT = (
    r'(?:用|按|按照|在|从|就)?\s*'
    r'(?P<place>(?:系统|平台|仓库|工厂|公司|厂|库|表)(?:里|内|中)|(?:手头|手上|眼前)的?)?'
    r'(?:(?:这|那)一?(?:批|份|套|组|张|个)|本)\s*(?:数据集|数据|报表|记录表)'
    r'\s*(?:的)?\s*(?:'
    r'从头(?:一直)?(?:至|到)尾|(?:从)?第一天(?:至|到)最后一天'
    r'|(?:(?:(?:能够?|可以|可)(?:查询?|查阅|统计)(?:到)?|所?覆盖)(?:的)?)?'
    r'(?:全部|整个|所有|完整)(?:的)?(?:时间范围|时间段|时段|日期范围|时间)'
    r'(?!戳|成本|开销|差|间隔))'
)


def postfix_filter_removal(subject):
    """An inverted instruction needs an explicit filter noun and an edit verb."""
    return (r'(?:把|将)?\s*(?:对)?' + subject + r'\s*(?:的|这[个项条])?\s*(?:筛选条件|筛选|条件|限制)'
            r'\s*[，,]?\s*(?:先|给)?(?:去掉|移除|清除|清掉|解除|撤销|撤掉|取消)(?:了|吧)?'
            r'(?=\s*(?:[，,；;。！？?!]|$|后[，,]|再查|再看|继续))')


# A quantifier alone can refer to members of any dimension. Only a time
# unit, an explicitly available snapshot, or both endpoints define coverage.
_FULL_PERIOD = re.compile(
    _SNAPSHOT + r'|'
    r'(?:全部|所有|整个|完整|全量)\s*的?\s*(?:'
    r'(?:可用|可查(?:询)?|已有|现有)\s*的?\s*(?:历史)?数据'
    r'|历史数据|有记录的(?:日期|日子|时间段|月份|年份)'
    r'|数据期(?:间)?|统计周期|(?:数据)?覆盖期(?:间)?|(?:数据覆盖的?|可用的?)?时间(?:范围|段|跨度))'
    r'|(?:从|自)?(?:最早有(?:数据|记录)的?那天|第一天有(?:数据|记录))'
    r'(?:起|开始)?(?:一直)?(?:至|到)(?:最后|最新)一天'
    r'|(?:从|自)?有记录以来'
    r'|从(?:最早(?:的)?|第一条)记录(?:一直)?(?:到|至)(?:最新(?:的)?|最后一条)记录'
    r'|从(?:最早|第)一天(?:到|至)(?:最后|最新)一天'
    r'|从(?:数据|记录)开始(?:一直)?(?:到|至)(?:数据|记录)?结束'
    r'|全时段'
    r'|(?P<reset>(?:不(?:限定|限制|限)(?:时间|日期)(?:范围)?'
    r'|(?:时间|日期)(?:范围)?不(?:限定|限制|限)'
    r'|(?:取消|清除|去掉|移除|解除)(?:时间|日期)(?:范围)?(?:的)?(?:限制|筛选条件|筛选|条件)'
    r'|' + postfix_filter_removal(r'(?:时间|日期)(?:范围)?') + r'))'
)


def normalize_full_period(text, protected=()):
    """Canonicalize explicit coverage before parsing dates or replaying a turn."""
    def replace(match):
        # A date reset changes one slot. Keep non-temporal filters on edits.
        if match['place']:
            # Preserve a site qualifier if the catalog treats it as a value.
            if any(term in match['place'] for term in protected):
                return match['place']+'全部历史'
        if match['reset'] and not re.search(r'(?:换到|改到|改为|换成|改成)\s*$', text[:match.start()]):
            return '改为全部历史'
        return '全部历史'

    text = _FULL_PERIOD.sub(replace, text)
    # A one-sided boundary must not collapse into the lone calendar date
    # after filler words are removed by the date parser.
    if re.search(r'(?:从|自)\s*有记录|有记录\s*(?:起|到|至|以来)', text):
        raise MetricPlanError('请写明起止日期，或明确查询整个覆盖期。')
    for span in _ALL_HISTORY.finditer(text):
        left, right = text[:span.start()], text[span.end():]
        if (re.search(r'(?:不看|不查|不含|不是|并非|不要|不能|别|不想|不应|排除|除了?|截至|截止到?|最近|只查部分)\s*(?:改为)?$', left)
                or re.match(r'\s*(?:以外|之外|除外|不限于|于)', right)):
            raise MetricPlanError('请明确使用完整数据期或一个具体时间范围。')
    text = re.sub(r'(?:改成|换成)\s*(?=全部历史)', '改为', text)
    return text


_TIME_CHANGE = re.compile(
    r'(?:只|仅)(?:改|换)(?:统计)?(?:时间|日期|月份)'
    r'|(?:把|将)(?:统计)?(?:时间|日期|月份)(?:改到|换到|调到|移到|切到)'
    r'|换到(?=\s*(?:(?:19|20)\d{2}(?:\s*年|-)|[一二三四五六七八九十]+\s*月|'+_ALL_HISTORY.pattern+r'))'
)


def _check_date_coverage(text, start, end):
    outside = _RECENT_MONTHS.sub(' ', text[:start] + ' ' + text[end:])
    if re.search(_DATE_FRAGMENT, outside):
        raise MetricPlanError('存在额外日期或混合时间粒度，请给出一个起止完整的日期范围。')


def _period(text):
    """Inclusive human ranges become exclusive SQL ends; no current-date guess."""
    cutoff = re.search(r'(?:截至|截止(?:到)?|直到|直至)\s*' + _DATE_FRAGMENT, text)
    date_unit = r'(?:\d\s*[年月日号]|季度|半年|(?:19|20)\d{2}-\d{1,2}(?:-\d{1,2})?(?![\d-]))'
    numbers = r'[\d一二两三四五六七八九十]'
    open_end = (r'(?:以[前后]|之[前后]|以来|至今|起(?:算)?|开始|前后|[初末底]|[上中下]旬|后'
                r'|前(?!\s*' + numbers + r')|前(?=\s*' + numbers + r'+\s*(?:天|日|年|个?月)))')
    if (cutoff and not _RECENT_MONTHS.search(text)) or re.search(date_unit + r'\s*' + open_end, text):
        raise MetricPlanError('请明确时间起止；当前支持单个完整日期或明确的闭合区间。')

    first = _DAY_DATE.search(text)
    if first:
        start_parts = tuple(map(int, re.findall(r'\d+', first[0])))
        end_parts = start_parts
        end_pos = first.end()
        connector = re.match(r'\s*' + _RANGE_CONNECTOR + r'\s*', text[end_pos:])
        if connector:
            next_pos = end_pos + connector.end()
            last = _DAY_DATE.match(text, next_pos)
            short = _SHORT_DAY.match(text, next_pos)
            if last:
                end_parts = tuple(map(int, re.findall(r'\d+', last[0])))
                end_pos = last.end()
            elif short:
                end_parts = (start_parts[0], int(short[1]) if short[1] else start_parts[1], int(short[2]))
                end_pos = short.end()
            else:
                raise MetricPlanError('日级区间需要起止日期，不能用月份代替其中一端。')
        elif re.search(r'(?:从|(?<!来)自)\s*$', text[:first.start()]):
            raise MetricPlanError('请明确时间起止，补充结束日期。')
        _check_date_coverage(text, first.start(), end_pos)
        try:
            start, end = dt.date(*start_parts), dt.date(*end_parts)
        except ValueError as error:
            raise MetricPlanError('日期无效，请检查年月日。') from error
        if end < start:
            raise MetricPlanError('日期先后顺序无效。若结束日期跨年，请写明年份。')
        return [start.isoformat(), (end + dt.timedelta(days=1)).isoformat()]

    month_range = re.search(
        r'(?<!\d)((?:19|20)\d{2})(?:\s*年\s*|-)(\d{1,2})\s*月?\s*' + _RANGE_CONNECTOR
        + r'\s*(?:((?:19|20)\d{2})(?:\s*年\s*|-))?(\d{1,2})(?!\d)(?:\s*月)?', text
    )
    if month_range:
        _check_date_coverage(text, month_range.start(), month_range.end())
        y,m,ey,em=month_range.groups()
        try:
            start=dt.date(int(y),int(m),1);end=dt.date(int(ey or y),int(em),1)
        except ValueError as error:raise MetricPlanError('月份范围无效。') from error
        if end<start:raise MetricPlanError('时间范围的先后顺序无效。')
        return [start.strftime('%Y-%m'),_month_shift(end.strftime('%Y-%m'),1)]

    if re.search(r'(?:从|(?<!来)自)\s*' + _DATE_FRAGMENT, text):
        raise MetricPlanError('请明确时间起止，补充结束日期。')
    if re.search(r'(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月\s*\d+', text):
        raise MetricPlanError('日级日期需写明日或号，请给出完整的年月日。')
    period = _calendar_period(text)
    if period is None and re.search(_DATE_FRAGMENT, _RECENT_MONTHS.sub(' ', text)):
        raise MetricPlanError('日期缺少年份，请写明完整年月。')
    return period


def _month_turn(text, correcting):
    # Ignore the optional location solely when deciding whether the user
    # supplied a new measure. All predicates are parsed from the original text.
    phrase = _MONTH_REGION.sub('', text, count=1) if _RELATIVE_MONTH.search(text) else text
    turn = _MONTH_TURN.fullmatch(phrase)
    if not turn and '同年' in phrase:
        # A scope-preserving preface may precede the month edit. Strip
        # it only for the time parser, never from predicate validation.
        prefix = _PRESERVE_CLAUSE.sub('', phrase)
        prefix = re.sub(r'^\s*(?:(?:其他|其余|原有)?(?:筛选条件|条件|筛选)(?:保持)?不变|沿用(?:之前|上次|原来)的?(?:筛选)?条件)\s*', '', prefix)
        candidate = _MONTH_TURN.fullmatch(prefix.lstrip('，,；; '))
        if candidate and candidate['same_year']:
            turn = candidate
    if turn and turn['explicit'] and not (correcting or turn['cue'] or turn['change'] or turn['again']):
        return None
    if turn and turn['explicit'] and turn['tail'].strip() and not (turn['cue'] or turn['change']):
        return None
    return turn


def _single_month(period):
    return period and len(period[0]) == 7 and _month_shift(period[0], 1) == period[1]


# Replacing the date field is a scope edit, independent of the time window.
_AXIS_ONLY = re.compile(
    r'\s*(?:只|仅)?(?:改为|改成|换成|改)?(?:按|以)(?:实际)?(?:收货|到货|送达|签收|下单|订购)'
    r'(?:月份?|日期|时间)(?:为准|统计|计算)?[，, ]*(?:(?:其余|其他)(?:条件)?不变)?[。？?]?\s*'
)


def _scope_only(text, turn, previous):
    if turn:
        return bool(re.fullmatch(r'[，,\s]*(?:(?:其他|其余)(?:条件|筛选)?不变)?\s*', turn['tail']))
    if _single_month(previous) and _cleared_fields(text) == {'state'}:
        rest = _CLEAR_FILTER.sub('', text, count=1)
        if re.fullmatch(r'[\s，,]*(?:(?:时间|其他|其余)(?:条件|范围)?不变)?[\s。？！?!]*', rest):
            return True
    return bool((_REGION_ONLY.fullmatch(text) and _single_month(previous)) or _AXIS_ONLY.fullmatch(text))


def _period_parts(text, previous, turn, catalog):
    """Both the active question and replayed history use the last resolved month."""
    if re.search(r'同比|环比|增长率', text) or ((turn or _RELATIVE_MONTH.search(text)) and _MONTH_COMPARISON.search(text)):
        raise MetricPlanError('当前不计算同比、环比或增减幅度，请单独查询一个期间的指标值。')
    other_dates = _RECENT_MONTHS.sub(' ', _RELATIVE_MONTH.sub(' ', text))
    if re.search(r'本月|今年|明年|去年|上年|同期|[上下](?:一?个)?季度|[一二两三四五六七八九十]月|[上下]\s*[两二三四五六七八九十\d]+\s*个月', other_dates):
        raise MetricPlanError('请明确月份和年份，不能推断当前日期或比较范围。')
    if turn and turn['number']:
        if not turn['same_year']:
            raise MetricPlanError('月份缺少年份，请写明完整年月或明确使用同年某月。')
        if not _single_month(previous):
            raise MetricPlanError('只替换月份需要一个已确认的单月基准，请写明年份。')
        # The previous year resolves only the date slot. A comma may
        # introduce a new clause, but never a second time window or a day.
        tail = turn['tail'].strip()
        name = tail.removeprefix('的').strip()
        if re.search(_DATE_FRAGMENT + r'|同年|[上下]旬|月底|月初|本月|当年|季度|半年',tail) or (
                _RELATIVE_MONTH.search(tail) or _RECENT_MONTHS.search(tail)):
            raise MetricPlanError('同年月份仅支持单个完整自然月，请明确一个时间范围。')
        if name and not re.match(r'[，,；;]',tail) and not any(
                a == 0 and b == len(name) for a,b,_ in _output_mentions(name, text, [], catalog)):
            raise MetricPlanError('请明确单个月份与输出指标，或使用完整年月。')
        month = int(turn['number'])
        if not 1 <= month <= 12:
            raise MetricPlanError('月份必须为1到12。')
        start = f'{previous[0][:4]}-{month:02d}'
        return None, [start, _month_shift(start, 1)]
    specified = _period(text)
    if '当月' in text and not _single_month(specified) and not (
            specified and re.search(r'按月|每月|月份|(?:送达|收货|下单|到货)月', text)
            and not re.search(r'当月(?:内|的?订单中|份|初|底|末)', text)):
        raise MetricPlanError('请明确当月指哪个年月。')
    return specified, _relative_period(text, specified, previous)


def _relative_period(question, period, previous):
    windows = list(_RECENT_MONTHS.finditer(question))
    shifts = list(_RELATIVE_MONTH.finditer(question))
    if len(windows) + len(shifts) > 1:
        raise MetricPlanError('存在多个相对月份，请明确一个统计范围。')
    if _ALL_HISTORY.search(question):
        if period is not None or windows or shifts:
            raise MetricPlanError('请明确使用全部历史或一个时间范围。')
        return None
    reference = re.search(r'(?:这|该)(半年|一年|个月|个季度)', question)
    if reference:
        size = {'半年': 6, '一年': 12, '个月': 1, '个季度': 3}[reference[1]]
        if (not previous or len(previous[0]) != 7 or _month_shift(previous[0], size) != previous[1]
                or (period and period != previous) or windows or shifts):
            raise MetricPlanError('指代的时间范围与上文不一致，请明确起止年月。')
    if not windows and not shifts:
        if period is None and _TIME_CHANGE.search(question):
            raise MetricPlanError('请明确新时间范围，例如完整年月。')
        return period
    anchor=period or previous
    if not _single_month(anchor):
        raise MetricPlanError('无法确认相对月份，请明确一个基准或截止年月。')
    if windows:
        value=windows[0][1];numbers={'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}
        count=int(value) if value.isdigit() else numbers.get(value)
        if count is None or not 1<=count<=36:raise MetricPlanError('最近月份范围需为1到36个月。')
        return [_month_shift(anchor[0],1-count),anchor[1]]
    if period and not re.search(r'(?:为|作为)基准|为参照', question):
        raise MetricPlanError('同时给出绝对和相对月份，请明确一个基准月。')
    if (re.match(r'份?\s*的?\s*(?:[初末底]|[上中下]旬|[前后]|以[前后来]|之[前后]|至|到|开始|起|\d+\s*[日号])',
                 question[shifts[0].end():])
            or re.search(r'(?:从|截至|截止到?|上|下)\s*$', question[:shifts[0].start()])):
        raise MetricPlanError('相对月份仅支持完整自然月，请写明日期范围。')
    offset = {'previous': -1, 'following': 1, 'prior_year': -12}[shifts[0].lastgroup]
    return [_month_shift(anchor[0], offset), _month_shift(anchor[1], offset)]


_DATE_BASIS_TERMS = re.compile(
    r'(?P<payment>(?:支付|付款|实付|交易)(?:发生|成功|完成)?(?:日期|时间|月份?|日))'
    r'|(?P<unavailable>(?:(?:预计|预估|预期|承诺)(?:实际)?(?:送达|收货|到货)'
    r'|发货|发运|出库|揽收|交运|审批|审核|订单确认|取消)(?:日期|时间|月份?|日)|签收(?:日期|时间|日))'
    r'|(?P<delivery>(?:实际)?(?:(?:送达|收货|到货)(?:日期|时间|月份?|日)|签收月份?|客户签收(?:日期|时间|日)))'
    r'|(?P<purchase>(?:下单|订购)(?:日期|时间|月份?|日))'
)


def _date_basis(question):
    # A definition of the on-time measure isn't a request to filter by ETA.
    # Only the actual calendar-day rule in the view is implied.
    if re.search(r'(?:准时|按时)(?:交付|送达)率', question):
        question = re.sub(
            r'(?:^|(?<=[，。！？；,;?!]))\s*(?:以|按|若|如果)?(?:预计|承诺)(?:送达|到货|收货)日(?:期)?'
            r'(?:当天|当日)(?:送达|签收|收货|到货)(?:也|仍|均)?(?:算作?|视为|计为|认定为)'
            r'(?:准时|按时)(?=[，。！？；,;?!]|$)', '', question)
    matches = list(_DATE_BASIS_TERMS.finditer(question))
    fields = {match.lastgroup for match in matches}
    if 'payment' in fields:
        raise MetricPlanError('支付记录没有付款日期字段。请选择按下单月份统计支付记录。')
    if 'unavailable' in fields:
        term = next(match[0] for match in matches if match.lastgroup=='unavailable')
        raise MetricPlanError(f'当前日期口径未定义“{term}”。请明确按下单时间或实际送达日期。')
    negation = r'(?:(?:不是|不要|不用|不再|无需|不|别)\s*(?:按(?:照)?|以|使用|用)|而非|而不是)\s*$'
    if len(fields)>1 or any(re.search(negation,question[:match.start()]) for match in matches):
        raise MetricPlanError('日期口径含冲突或否定。请明确一个下单时间或实际送达日期口径。')
    if fields:
        return fields.pop()
    if re.search(r'实际(?:收货|到货|送达)|按送达',question):
        return 'delivery'
    return 'purchase' if '下单' in question else None


_STATE_START = r'(?:(?<![A-Za-z0-9_])|(?<=(?:19|20)\d{2}-\d{2})(?=[A-Za-z0-9_]+\s*州))'
_STATE_CODE = _STATE_START + r'[A-Za-z]{2}(?![A-Za-z0-9_])'
_STATE_VALUE = r'[A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*'
_STATE_NOT_EQUAL = {'不等于', '不是', '不为', '!=', '<>', '≠'}
_STATE_ASSIGNMENT = re.compile(
    r'(?<![A-Za-z0-9_])(?:客户州(?:代码)?|州(?:代码)?|customer_state)\s*'
    r'(?P<op>不等于|不是|不为|!=|<>|≠|>=|<=|等于|为(?!\s*(?:什么|何|维度|分组|粒度|口径|基准|单位))'
    r'|是(?!\s*(?:否|什么|哪|如何|怎样|多少))|=|＝|>|<)\s*'
    rf"(?P<value>'{_STATE_VALUE}'|\"{_STATE_VALUE}\"|“{_STATE_VALUE}”|{_STATE_VALUE})?(?:\s*州)?",
    re.I,
)


def _assigned_state(match, allowed):
    value = (match['value'] or '').strip('\'"“”').upper()
    return value if value in allowed and match['op'] not in {'>', '>=', '<', '<='} else None


def _state(text, allowed):
    explicit = re.findall(_STATE_START + r'([A-Za-z][A-Za-z0-9_]*)\s*州', text)
    if any(value.upper() not in allowed and not re.fullmatch(r'top\d+', value, re.I) for value in explicit):
        raise MetricPlanError('州代码无效，请使用已定义的客户州。')
    if any(_assigned_state(match, allowed) is None for match in _STATE_ASSIGNMENT.finditer(text)):
        raise MetricPlanError('州代码或比较方式无效，请使用已定义的客户州代码，并明确包含或排除。')
    values=list(dict.fromkeys(v.upper() for v in re.findall(_STATE_CODE,text)))
    known=[v for v in values if v in allowed]
    if len(known)>1:raise MetricPlanError('当前单次查询需要明确一个客户州，或查询全部州。')
    return known[0] if known else None


def _group_ranking_refusal(text):
    if (re.search(r'每个?(?:客户州|州|月|品类|支付方式)|各州内|组内', text)
            and re.search(r'前\s*[一二两三四五六七八九十\d]|排名|最多|最高|最少|最低|top\s*\d', text, re.I)):
        # “每个州的销量，按销量降序取前五名，返回州、销量” names one
        # global axis. It is not a top-N partitioned by a second dimension.
        axis = re.search(r'每个?(客户州|州|月|品类|支付方式)的', text)
        listed = re.search(r'(?:列出|返回|给出)\s*(' + _DIMENSION_TERM + r')\s*[、和与,，]', text)
        if (axis and listed and _ORDER_DIRECTION.search(text) and re.search(r'取前\s*[\d一二两三四五六七八九十]+名', text)
                and not re.search(r'组内|各取|分别取|各自|每组|各州内', text)):
            key = _DIMENSION_NAMES.get(axis[1], 'month')
            if _DIMENSION_NAMES[listed[1]] == key:
                # Remove calendar literals so 年/月 does not add an axis.
                dimensions = {_DIMENSION_NAMES[m[0]] for m in re.finditer(_DIMENSION_TERM, re.sub(_DATE_FRAGMENT, '', text))}
                if dimensions <= {key}:
                    return None
        return '当前支持全局排名，组内排名尚未定义，请明确全局Top N或分组内规则。'
    return None


def _rank_limit(text):
    text=re.sub(r'前[一二两三四五六七八九十\d]+(?:个?月|天|年|问|次问|次回答)', '',text)
    if re.search(r'最低|最少|倒数',text):
        # An explicit sort field and ascending direction distinguish a
        # bottom-N request from a per-order constraint or a missing bound.
        bound = _RANKED_DIMENSION.search(text)
        if not (bound and bound['degree'] in ('最低','最少') and _ORDER_DIRECTION.search(text)
                and not re.search(r'最低|最少|倒数', _RANKED_DIMENSION.sub('', text))):
            raise MetricPlanError('最低或最少排名需明确升序指标、维度及数量，不能推断倒数名次。')
    # “最多3笔” could constrain payments per order. Only a named
    # dimension following N identifies a global ranking.
    residual = _RANKED_DIMENSION.sub(' ', text)
    if re.search(r'(?:降序|从高到低|从多到少)\s*(?:列出|给出|返回|取)?前\s*[\d一二两三四五六七八九十]+\s*[个种]?(?:'+_DIMENSION_TERM+r')',text):
        residual = re.sub(r'(?:收款|商品成交额|支付总额|订单量|订单数|支付笔数)最多(?=[，,。；;？?])','',residual)
    if '最多' in residual:
        raise MetricPlanError('请明确排名数量和分组对象，例如支付记录笔数最多的5个客户州。')
    values=re.findall(r'(?:前|最[高低多少]的?|(?<![a-z])top)\s*(-?\d+|[一二两三四五六七八九十]+)(?![\d一二两三四五六七八九十百千万])',text,re.I)
    if not values:
        if re.search(r'最高|(?:前|top)\s*[一二两三四五六七八九十百千万]',text,re.I):raise MetricPlanError('请明确1到1000的前N名。')
        return None
    if len(values)!=1:raise MetricPlanError('请明确一个排名数量。')
    value=values[0];digits={'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9}
    if value.lstrip('-').isdigit():limit=int(value)
    elif value in digits:limit=digits[value]
    elif value.count('十')==1:
        tens,ones=value.split('十')
        if (tens and tens not in digits) or (ones and ones not in digits):raise MetricPlanError('排名数量无法确认。')
        limit=10*digits.get(tens,1)+digits.get(ones,0)
    else:raise MetricPlanError('排名数量无法确认。')
    if not 1<=limit<=1000:raise MetricPlanError('排名数量必须是1到1000。')
    return limit


def selected_plan_examples(question, catalog):
    # Exact domain terms select examples; unrelated multi-metric examples must
    # not change a scalar question's requested output columns.
    return [e for e in catalog.get('plan_examples',[])
            if any(term.casefold() in question.casefold() for term in e['match_terms'])]


_DIMENSION_NAMES = {'客户州':'state','州':'state','下单月份':'month','月份':'month',
                    '送达月份':'month','实际送达月份':'month','收货月份':'month','实际收货月份':'month',
                    '到货月份':'month','实际到货月份':'month','签收月份':'month',
                    '商品品类':'category','品类':'category','支付方式':'payment_type','付款方式':'payment_type'}
_DIMENSION_NAMES.update({name[:-1]: 'month' for name in _DIMENSION_NAMES if name.endswith('月份') and name != '月份'})
_DIMENSIONS = set(_DIMENSION_NAMES.values())
_DIMENSION_TERM = '|'.join(sorted(_DIMENSION_NAMES,key=len,reverse=True))
_RANKED_DIMENSION = re.compile(
    r'(?P<degree>最多|最高|最低|最少)的?\s*(?:\d+|[一二两三四五六七八九十]+)\s*[个种]?\s*(?P<dimension>' + _DIMENSION_TERM + r')'
)
_DIMENSION_FIRST_RANK = re.compile(
    r'哪(?:些|几个|\s*(?P<lead_count>\d+|[一二两三四五六七八九十]+)\s*[个种类]?)\s*'
    r'(?P<dimension>' + _DIMENSION_TERM + r')的?\s*'
    r'(?P<measure>[A-Za-z\u4e00-\u9fff]{1,24}?)\s*(?P<degree>最多|最高|最低|最少)'
    r'(?(lead_count)(?=\s*(?:$|[，,？?。；;]))|[，,？?。\s]*(?:取|列出|返回)\s*前\s*(?P<count>\d+|[一二两三四五六七八九十]+)\s*名)'
)


def _grouping_override(question, catalog):
    # Calendar basis and grouping are separate slots. '按收货月计算' can
    # describe a single month, whereas '按收货月分组' requests a series.
    question = re.sub(r'(?:按|以)(?:实际)?(?:下单|收货|到货|送达|签收)月份?(?:为准|来?计算|算)', ' ', question)
    positive={};negative=set()
    for dimension,phrases in catalog.get('grouping_phrases',{}).items():
        for phrase in phrases:
            for match in re.finditer(re.escape(phrase),question):
                prefix=question[max(0,match.start()-5):match.start()].rstrip()
                if re.search(r'(?:不(?:要|需要|需|再)?|无需|取消)$',prefix):negative.add(dimension)
                elif not re.match(r'\s*(?:筛选|过滤|限定)',question[match.end():]):positive[dimension]=min(positive.get(dimension,match.start()),match.start())
    for clause in re.finditer(r'按([^，。；？?]+)',question):
        tail=clause[1];offset=0;entries=[]
        while True:
            match=re.match(r'\s*('+_DIMENSION_TERM+')',tail[offset:])
            if not match:break
            entries.append((_DIMENSION_NAMES[match[1]],clause.start(1)+offset+match.start(1)))
            offset+=match.end();separator=re.match(r'\s*(?:和|与|及|、|再按)\s*',tail[offset:])
            if not separator:break
            offset+=separator.end()
        prefix=question[max(0,clause.start()-5):clause.start()].rstrip()
        if re.match(r'\s*(?:筛选|过滤|限定)',tail[offset:]):continue
        for dimension,pos in entries:
            if re.search(r'(?:不(?:要|需要|需|再)?|无需|取消)$',prefix):negative.add(dimension)
            else:positive[dimension]=min(positive.get(dimension,pos),pos)
    if set(positive)&negative or len(positive)>2:raise MetricPlanError('当前指标层最多支持两个同粒度分组维度，请明确分组。')
    if positive:return sorted(positive,key=positive.get)
    return [] if negative else None


def _metric_labels(catalog):
    if catalog.get('kind')=='fact-v1':
        return {k:spec['label'] for k,spec in catalog['metrics'].items()}
    labels={}
    for view in catalog['views'].values():
        for key,value in view['metrics'].items():labels.setdefault(key,value['label'])
    return labels


_PER_ORDER = r'每一?(?:单|[个张]?订单)'
_MEAN_PER_ORDER = rf'(?:平均{_PER_ORDER}|{_PER_ORDER}的?平均)(?:实际)?(?:支付|实付|付款|付)了?'
_ORDER_PAYMENT_AVERAGE = re.compile(
    rf'{_MEAN_PER_ORDER}(?:多少(?:钱|金额)?|的?(?:金额|额))'
    rf'|{_PER_ORDER}(?:支付|实付|付款)(?:金额|额)的?(?:平均值?|均值)'
)
_RECORD_PAYMENT_AVERAGE = re.compile(
    r'(?:支付|付款)记录的?(?:平均|均值)'
    r'|(?:平均(?:每笔|单笔)|(?:每笔|单笔)平均)(?:实际)?(?:支付|实付|付款|付)'
    r'|(?:单笔|每笔|每条)(?:实际)?(?:支付|付款|实付)(?:记录)?(?:金额|额)?的?(?:平均|均值)'
)


def _literal_metric(question, catalog):
    # Conservative linking to the existing canonical measure names. Multiple
    # requested outputs and negated names remain outside this scalar shortcut.
    if re.search(r'和|与|及|分别|依次|同时|、',question):return None
    found=set()
    for pattern, metric in ((_ORDER_PAYMENT_AVERAGE, 'aov'), (_SOLD_ITEMS, 'items'), (_BUYER_COUNT, 'buyers')):
        if any(not _NEGATED_OUTPUT.search(question[:m.start()]) for m in pattern.finditer(question)):
            found.add(metric)
    for metric,label in _metric_labels(catalog).items():
        name=re.split(r'[（(，,]',label,maxsplit=1)[0]
        for match in re.finditer(re.escape(name),question):
            prefix=question[max(0,match.start()-5):match.start()].rstrip()
            if not re.search(r'(?:不(?:要|需要|需|查)?|无需)$',prefix):found.add(metric)
    return next(iter(found)) if len(found)==1 else None


_ORDER_AMOUNT_NAMES = r'订单支付总额|订单总支付额|订单实付金额|每单支付金额|每单实付金额'
_ORDER_AMOUNT = rf'(?:{_ORDER_AMOUNT_NAMES}|支付总额|总支付额)'
_RECORD_AMOUNT = r'(?:单笔金额|单笔支付记录金额|单笔支付金额|每笔支付金额|支付记录的金额|支付记录金额)'
_ORDER_REFERENCE = r'(?:这些|上述|这批|该批|刚才的|上一问的|该)(?:已送达)?订单'
_CANCEL_DENOMINATOR = '订单取消率的分母包含所选范围的全部订单状态。请先解除状态筛选和仅适用于已送达订单的金额条件。'
_WHOLE_ORDER_PREFIX = rf'(?:{_ORDER_REFERENCE}\s*的?\s*)?整单的?\s*'
_PAYMENT_TOTAL_NAMES = r'(?:(?:支付|付款)(?:总金额|总额|金额|额)|实付(?:总金额|总额|金额)|总(?:支付|付款)额)'
_WHOLE_ORDER_AMOUNT = re.compile(
    rf'(?:{_WHOLE_ORDER_PREFIX}|(?:{_ORDER_REFERENCE}|订单)\s*的?\s*(?:全部|所有)(?:(?:支付|付款)方式的?)?\s*)'
    rf'(?:{_PAYMENT_TOTAL_NAMES}|(?:支付|付款)记录(?:的)?(?:总金额|总额|金额|额))'
    rf'|{_ORDER_REFERENCE}\s*的?\s*{_PAYMENT_TOTAL_NAMES}'
    rf'|{_ORDER_AMOUNT_NAMES}'
    rf'|(?P<unspecified>{_WHOLE_ORDER_PREFIX}(?:总金额|总额|金额))'
)
_NEGATED_OUTPUT = re.compile(r'(?:不要|不查|无需|不需要)\s*$')
_PAYMENT_FIELD = r'(?:支付方式|付款方式|(?ai:\bpayment_type\b))'
_PAYMENT_ALIASES = {
    '信用卡': 'credit_card', 'credit_card': 'credit_card',
    '借记卡': 'debit_card', 'debit_card': 'debit_card',
    '银行付款单': 'boleto', '银行票据': 'boleto', 'boleto': 'boleto',
    '代金券': 'voucher', 'voucher': 'voucher',
    '未定义支付方式': 'not_defined', 'not_defined': 'not_defined',
}
_PAYMENT_CODES = '|'.join(alias for alias in _PAYMENT_ALIASES if alias.isascii())
_PAYMENT_NAMES = '|'.join(alias for alias in _PAYMENT_ALIASES if not alias.isascii())
# Read the full code-like token so a suffix cannot be mistaken for a known value.
_PAYMENT_TOKEN = re.compile(
    rf'(?P<value>{_PAYMENT_NAMES}|(?ai:\b(?:{_PAYMENT_CODES})\w*\b))'
    rf'(?:\s*[（(]\s*(?P<code>(?ai:{_PAYMENT_CODES}))\s*[）)])?',
)
_PAYMENT_EQ = {'为', '是', '等于', '=', '＝', 'is'}
_PAYMENT_NE = {'不为', '不是', '不等于', '!=', '<>', '≠', 'is not'}
_PAYMENT_ASSIGNMENT = re.compile(
    rf'(?<![A-Za-z0-9_])(?P<field_quote>[`"]?){_PAYMENT_FIELD}(?P=field_quote)\s*'
    r'(?P<op>不等于|不是|不为|等于|为(?!\s*(?:什么|何|维度|分组|粒度|口径|基准|单位))'
    r'|是(?!\s*(?:否|什么|哪|如何|怎样|多少))|[=!<>~＝＜＞！≠≤≥]+|大于|小于|超过|低于'
    r'|(?a:\b(?:is(?:\s+not)?|(?:not\s+)?(?:in|i?like|between|similar\s+to|regexp|rlike))\b))\s*',
    re.I,
)
_PAYMENT_VALUE_END = re.compile(
    r'\s*(?:$|[，,。；;？?！!、）)`]|的|已送达|订单|(?:支付|付款)(?:记录|金额|总额)|并且|且|同时|以及|\bAND\b)',
    re.I,
)
_PAYMENT_RECORD_NOUN = re.compile(r'\s*的?\s*(?:支付|付款)记录(?!\s*的?\s*(?:金额|总额|合计|笔数|数量))')
_PAYMENT_RECORD_ABSENCE = r'(?:从未(?:有|出现)|没有|不存在|未出现|未有|无|不包含|不包括|不含)(?:\s*任何)?'
_PAYMENT_RECORD_ABSENCE_END = re.compile(rf'{_PAYMENT_RECORD_ABSENCE}\s*$')
_PAYMENT_RECORD_PRESENCE = re.compile(
    r'(?<!所)(?:至少\s*有?\s*(?:一|1)\s*(?:笔|条)|'
    r'(?:存在|含有|包含|有)(?:\s*至少\s*(?:一|1)\s*(?:笔|条))?)\s*$'
)
_PAYMENT_RECORD_RESTRICTED = re.compile(
    r'(?:(?:只|仅|仅仅|唯独)(?:有|含有|包含|存在)?'
    r'|全是|都是|均为|均是|全部为|全部是|是否|有没有|可能|不是|并非|不一定)\s*$'
)
_PAYMENT_RECORD_COUNT = re.compile(r'(?:\d+|[零〇一二两三四五六七八九十百千万]+|多|若干)\s*(?:笔|条)\s*$')
_PAYMENT_TALLY = r'(?:一共|总共|共计|合计|共)?(?:有|了)?(?:多少|几)笔'
_PAYMENT_ROWS = re.compile(
    r'(?:支付|付款)记录\s*[。；，,;]\s*(?:这样的|这些|上述|这类)记录(?:一共|共有|有)?(?:多少|几)笔|'
    rf'付了(?:多少|几)笔(?=\s*(?:[，,。；;？?]|$))|(?:支付|付款)记录\s*[，,]\s*的?\s*{_PAYMENT_TALLY}|'
    rf'(?:(?:一共|总共|共计)\s*)?(?:支付|付款)(?:记录)?的?(?:总?笔数|{_PAYMENT_TALLY})'
    r'|(?:支付|付款)记录(?:数(?:量)?|(?:有)?(?:多少|几)条)'
    r'|(?:有)?(?:多少|几)(?:笔|条)\s*(?:支付|付款)(?:记录|(?=[，,。？?呢]|$))'
)
_PAYMENT_COLUMNS = re.compile(
    r'(?:支付|付款)记录\s*[，,：:]\s*(?:(?:金额合计|合计金额)\s*(?:和|与|及|、)\s*)?(?P<count>总?笔数)'
)
_DISTINCT_ORDER_COUNT = r'有?(?:多少|几)[个张]?不同的?订单'
_DISTINCT_ORDER_USE = _DISTINCT_ORDER_COUNT + r'(?:使用|用|采用)过?\s*'
_BUYER_COUNT = re.compile(
    r'有?(?:多少|几)[位名个]?(?:(?:不同|不重复|去重)的?)?成交(?:买家|客户)'
    r'|成交(?:买家|客户)(?:人数|数|(?:共有|有|共|一共|总共)?(?:多少|几)[人位名个](?!\s*订单))'
)
_SOLD_ITEMS = re.compile(r'(?:卖出|卖|售出|销售)了?(?:多少|几)件(?:商品)?')
_TWO_OR_MORE = r'(?:(?:不少于|至少)\s*[两二2]\s*[笔条]|[两二2]\s*[笔条]\s*(?:及?以上|或(?:者)?更多(?:笔)?)|多笔)'
_MULTIPAY_CONDITION = (
    rf'(?:(?:实际)?(?:支付|付款)(?:记录)?(?:笔数)?(?:有|为|了)?\s*{_TWO_OR_MORE}'
    rf'|{_TWO_OR_MORE}\s*(?:支付|付款)(?:记录)?)'
)
_MULTIPAY_ORDERS = re.compile(
    rf'(?:{_MULTIPAY_CONDITION}(?:的?(?:已送达)?订单(?:数(?:量)?|量|共?有(?:多少(?!笔)|几(?:单|个)))'
    r'|的共?有(?:多少|几)单)'
    rf'|(?:多少|几)(?:[个张]?(?:已送达)?订单|单)(?:实际)?(?:有|包含|含有|使?用了?|分[成了]|拆[成为]|拆分[成为])'
    rf'{_MULTIPAY_CONDITION}(?=\s*(?:$|[，,。？?呢（(]|且|并|同时)))'
    # The catalog label ends with a negative gloss distinguishing installments.
    r'(?:\s*[，,（(]\s*(?:不是|并非|而非|非)分期数[）)]?(?=[。？?]|$))?'
)
# A standalone gloss can define how to count the same orders. Only
# consume a complete definition of the supported threshold; other numbers
# and qualifiers must still pass all residual predicate checks.
_MULTIPAY_DEFINITION = re.compile(
    rf'(?:^|(?<=[，,。；;？?（(]))\s*多笔(?:支付|付款)?(?:按|指|是指|定义为){_MULTIPAY_CONDITION}'
    r'(?:计算|统计)?(?=\s*(?:[，,。；;？?）)]|$))|'
    rf'(?:^|(?<=[，,。；;？?（(]))\s*(?:每单|同一订单)?{_MULTIPAY_CONDITION}'
    r'\s*(?:算|记|计)(?:作|为|成)?\s*[一1]单(?=\s*(?:[，,。；;？?）)]|$))'
)
_UNRESOLVED_PAYMENT_COUNT = re.compile(
    r'(?:支付|付款)(?:记录)?(?:笔数)?(?:了|过)?\s*(?:恰好|刚好|正好|为|有|是|仅有|最多|至多|不?多于|不?少于|不?超过)?'
    r'\s*[\d零一二两三四五六七八九十多]+\s*笔'
    r'|[\d零一二两三四五六七八九十多]+\s*[笔条](?:以[上下内])?\s*(?:支付|付款)(?:记录|方式|的?(?:已送达)?订单)'
)
_CONFLICTING_COUNT_PREFIX = re.compile(
    r'(?:[没未无不非]|排除|剔除|[仅只]有|恰好|刚好|正好|最多|至多|超过|少于|多于|等于)[^，,。；;？?且和与]*$'
    r'|[\d零一二两三四五六七八九十百千万.]\s*$'
)
_RECORD_METRICS = {'payments', 'payment_records'}
_BRL_UNIT = r'BRL|(?:巴西)?雷亚尔'
_TALLY_AMOUNT = re.compile(
    r'\s*(?:[，,。；;？?！!、]|和|以及|及|与)?\s*(?:这些记录|对应的?|再看)?\s*'
    r'(?P<amount>(?:合计|总计|一共|共计)(?:是|为)?\s*(?:多少|几)\s*(?:' + _BRL_UNIT + r'))'
    r'(?=\s*(?:$|[，,。；;？?！!呢]))', re.I)
_UNKNOWN_PAYMENT = '未知或未定义的支付方式，请使用信用卡、借记卡、boleto或voucher等已定义值。'
_CLEAR_FIELDS = {
    'state': r'(?:客户)?州(?:代码)?|(?:客户)?地区',
    'order_status': r'(?:订单)?状态',
    'payment_type': _PAYMENT_FIELD,
    'category': r'(?:商品)?品类',
    'order_payment_total': _ORDER_AMOUNT + r'|(?:订单|整单)?金额|整单支付总额',
    'payment_record_value': _RECORD_AMOUNT + r'|单笔金额',
}
_CLEAR_MARKER = re.compile(r'不限定|不限制|不限')
_CLEAR_FILTER = re.compile(
    r'(?:' + _CLEAR_MARKER.pattern + r')\s*(?:'
    + '|'.join(f'(?P<{field}>{pattern})' for field, pattern in _CLEAR_FIELDS.items())
    + r')(?:\s*(?:筛选|条件|限制))?'
)
_CLEAR_LIST = re.compile(r'\s*(?:以及|和|与|及|、)\s*(?:' + '|'.join(_CLEAR_FIELDS.values()) + r')')
_REMOVE_SUFFIX = r'(?:筛选|条件|限制)\s*(?:去掉|移除|清除|取消(?!率))'
# A transition is consumed only if the remainder is an entire positive
# removal clause. Do not strip a leading negation, an arbitrary condition
# or any of the subsequent clauses.
_EDIT_START = (r'(?:^|(?<=[，,。；;？?]))\s*'
               r'(?:(?:接下来|接着|然后|随后|下一步|再)\s*)?(?:请\s*)?')
_NAMED_REMOVAL = re.compile(
    _EDIT_START + r'(?:把|将)?\s*'
    r'(?P<field>' + '|'.join(_CLEAR_FIELDS.values()) + r')\s*' + _REMOVE_SUFFIX + r'(?=\s*(?:[，,。；;？?]|$))'
)
_PREFIX_REMOVAL = re.compile(
    _EDIT_START + r'(?:去掉|移除|清除|解除|取消)\s*'
    r'(?P<field>' + '|'.join(_CLEAR_FIELDS.values()) + r')\s*(?:筛选|条件|限制)(?:以后|后)?(?=\s*(?:[，,。；;？?]|$))'
)
_FIELD_UNLIMITED = re.compile(
    _EDIT_START + r'(?P<field>' + '|'.join(_CLEAR_FIELDS.values()) + r')\s*不限(?:了)?(?=\s*(?:[，,。；;？?]|$))'
)
_KEEP_AMOUNT_BOUND = re.compile(r'(?:沿用|保持|还是)(?:这个|该|原来的?|之前的?|上次的?)?金额(?:门槛|限制|阈值|条件)')


_ORDER_DIRECTION = re.compile(
    r'(?P<asc>升序|(?:从|由)(?:低[到至]高|小[到至]大|少[到至]多|早[到至]晚))'
    r'|(?P<desc>降序|(?:从|由)(?:高[到至]低|大[到至]小|多[到至]少|晚[到至]早))'
)


# Only a month count governed by an explicit sort is a ranking bound.
# Normalize it before the calendar parser can treat it as a relative date.
_MONTH_SELECTION = re.compile(
    r'(?P<lead>(?:' + _ORDER_DIRECTION.pattern + r')'
    r'(?:排序|排列)?\s*[，,]?\s*(?:只|仅)?(?:取|保留|留|选|要|显示|列出|返回|看)\s*前)'
    r'\s*(?P<size>[\d一二两三四五六七八九十]+)\s*个\s*月份?(?=\s*(?:$|[，,。；;！？?]))')


_NUMERALS = {'零':0, '一':1, '两':2, '二':2, '三':3, '四':4, '五':5, '六':6, '七':7, '八':8, '九':9, '十':10}
_ROUNDING = re.compile(r'(?:四舍五入(?:到|保留|留)?|保留)\s*([0-6零一二两三四五六])\s*位小数')
_LATE_COMPARISON = (r'实际(?:收货|送达|到货|签收)日(?:期)?\s*晚于\s*'
                    r'(?:预计|承诺)(?:收货|送达|到货|签收)日(?:期)?')
_CANCEL_PART = re.compile(r'其中(?:有)?(?:(?:多少|几)单(?:后来|被|已)?取消|'
                          r'(?:已)?取消(?:了|的)?(?:(?:多少|几)单|订单数|订单量|单量))')


def _rounding(text):
    if not re.search(r'四舍五入|位小数|截断|向[上下]取整', re.sub(
            r'(?:不|不要|不用|无需)四舍五入(?=[，,。！？?；;]|$)', '', text)):
        return None
    matches = list(_ROUNDING.finditer(text))
    if (len(matches) != 1 or re.search(r'四舍五入|位小数|截断|向[上下]取整', _ROUNDING.sub('', text))
            or re.search(r'(?:不要|不用|不|无需|逐笔|每笔|逐单|每单|先|不必|避免|不能|不得)\s*$', text[:matches[0].start()])):
        raise MetricPlanError('请指定一个汇总结果的四舍五入精度，支持零到六位小数。')
    token = matches[0][1]
    return int(token) if token.isdigit() else _NUMERALS[token]


def _aggregate_terms(text):
    # A conditional count is a projection. Filtering the whole query by
    # cancelled status would silently change the denominator of the total.
    if re.search(r'全部状态|所有状态', text) and _CANCEL_PART.search(text):
        text = _CANCEL_PART.sub('取消单量', text)
        text = re.sub(r'(?:总共|一共)?下了(?:多少|几)单', '订单数', text)
        text = re.sub(r'(?:订单总数|下单总数)(?:包括|包含|计入)(全部状态|所有状态)', r'\1', text)
        text = re.sub(r'(全部状态|所有状态)(?:都|均)?(?:计入|纳入)(?:下单|订单)总数', r'\1', text)
        text = re.sub(r'(全部状态|所有状态)的(?=下单量)', r'\1', text)
    # Day-level lateness is defined on the order. The two dates compared
    # here do not select the date dimension used for filtering or grouping.
    text = re.sub(r'(?:延误|延迟|逾期|晚到)的?(?:订单数|订单量|单量)', '延误单量', text)
    text = re.sub(r'(?:有)?(?:几|多少)单' + _LATE_COMPARISON + r'(?=[，,。！？?；;]|$)', '延误单量', text)
    if '延误单量' in text:
        text = re.sub(_LATE_COMPARISON + r'(?:才)?(?:算|称为|视为)(?:延误|延迟|逾期|晚到)(?=[，,。！？?；;]|$)', '', text)
    return text


def _normalize_scope_terms(text):
    text = _aggregate_terms(normalize_full_period(text))
    text = _MONTH_SELECTION.sub(r'\g<lead>\g<size>名', text)
    text = re.sub(r'往([前后])(?:推|移)(?=一个月)', r'往\1', text)
    text = re.sub(r'(下单|送达|收货|到货)的(?=月份|日期|时间)', r'\1', text)
    text = re.sub(r'(最[高低多少]的?\s*(?:\d+|[一二两三四五六七八九十]+)\s*个)月(?!份)', r'\1月份', text)
    text = re.sub(r'(?:分月份|分月|逐月)(?=统计|列|汇总|看|展示|拆|[，,。；;？?]|$)', '按月', text)
    # Expand the dimension shorthand only when the payment axis is explicit.
    if '支付方式' in text or '付款方式' in text:
        text = re.sub(r'(最[高低多少]的?\s*[\d一二两三四五六七八九十]+\s*种)方式', r'\1支付方式', text)
    # Normalize modifier scope only on complete count phrases. Otherwise a
    # status adjective can denote a predicate on the entire population.
    text = re.sub(r'(全部状态|所有状态|已送达)的(?=订单(?:数|量))', r'\1', text)
    # A preposed top-N dimension may have intervening scope modifiers.
    # Reposition only the bound, retaining every word of the requested scope.
    text = re.sub(
        r'哪\s*(?P<n>\d+|[一二两三四五六七八九十]+)\s*个?月(?!份)'
        r'(?P<body>[^，,。！？?；;]{1,36}?)(?P<degree>最高|最多|最低|最少)(?=[，,。！？?；;]|$)',
        r'\g<body>\g<degree>的\g<n>个月份', text)
    for removal in (_NAMED_REMOVAL, _PREFIX_REMOVAL, _FIELD_UNLIMITED):
        text = removal.sub(r'不限\g<field>', text)
    return re.sub(
        r'(最多|最高)(?:的?前|的?是哪)\s*(\d+|[一二两三四五六七八九十]+)\s*个?\s*(' + _DIMENSION_TERM + r'|月)',
        lambda m: m[1] + '的' + m[2] + '个' + ('月份' if m[3] == '月' else m[3]), text)


_SAME_CATEGORY = re.compile(r'(?:该|这(?:一|个)?|同一|原来的?|上次的?)(?:商品)?品类')
_SAME_METHOD = re.compile(r'(?:该|这(?:一|个)?|同一[种个]?|原来的?|上次的?)(?:支付|付款)方式')
_NARROW_RECORD = re.compile(r'(?:只看|仅看|仅限|只保留|仅保留|(?<!不)限定)\s*(?:' + _RECORD_AMOUNT + ')')
_SAME_SCOPE = re.compile(r'保持|继续|照旧|保留|其余不变|不改|同样(?:的)?条件|这(?:些|批)记录|同一个月|这个州')


def _contextual_turn(text, prior, source, catalog):
    # A free-standing currency total can inherit a single payment tally,
    # never a grouped result, a count of orders, or an absent record scope.
    if (source and any(f['field'] in {'payment_type', 'payment_record_value'} for f in prior)
            and _TALLY_AMOUNT.fullmatch(re.sub(r'^\s*(?:那(?:么)?[，,]?)?', '', text).rstrip('。？?！!呢 '))):
        if _previous_scalar(source, prior, catalog) == ['payment_records']:
            return '沿用筛选条件，查询支付记录金额合计'
    # A short label may clear the only active amount bound, not a new predicate.
    if re.search(r'不限(?:制|定)?支付金额', text):
        fields = {f['field'] for f in prior} & {'order_payment_total', 'payment_record_value'}
        if len(fields) != 1:
            raise MetricPlanError('请明确清除的是单笔支付金额还是订单支付总额。')
        label = '单笔支付金额' if 'payment_record_value' in fields else '订单支付总额'
        text = re.sub(r'(不限(?:制|定)?)支付金额', r'\1' + label, text)
    return text


def _check_references(text, filters):
    # A reference can bind to a local value as well as an inherited value,
    # but a grouping dimension, a cleared value or an exclusion isn't a value.
    for pattern, key, name in ((_SAME_CATEGORY, 'category', '品类'), (_SAME_METHOD, 'payment_type', '支付方式')):
        if pattern.search(text) and not any(f['field'] == key and f['op'] == 'eq' for f in filters):
            raise MetricPlanError(f'缺少可沿用的单个{name}，请明确筛选值。')


def _cleared_fields(question):
    return {match.lastgroup for match in _CLEAR_FILTER.finditer(question)}


def _payment_value(match):
    value = _PAYMENT_ALIASES.get(match['value'].casefold())
    if value is None:
        raise MetricPlanError(_UNKNOWN_PAYMENT)
    if match['code'] and match['code'].casefold() != value:
        raise MetricPlanError('支付方式的名称与代码冲突，请明确一个值。')
    return value


# A minimum number of *all* rows per order is not the count of matching
# tenders. Keep it separate from a per-payment amount and from installments.
_ORDER_RECORD_MIN = re.compile(
    r'(?:只保留|仅保留|筛选出?)\s*(?:至少|不少于)有?\s*([1-9]\d{0,5}|[一二两三四五六七八九十])\s*'
    r'[条笔](?:实际)?(?:支付|付款)记录的?订单'
    r'|(?:并且|且|同时)(?:实际)?(?:支付|付款)记录(?:数)?(?:至少|不少于)\s*'
    r'([1-9]\d{0,5}|[一二两三四五六七八九十])\s*[笔条](?=[，,。？?；;]|$|的?(?:订单(?:数|量)|有?(?:几|多少)单))'
)


def _condition_parts(question, catalog, previous_filters=()):
    """Parse the supported predicate grammar independently of output measures.

    Values become typed filter IDs, never SQL. Recognized spans are removed
    before output linking; residual comparisons fail closed rather than vanish.
    """
    if re.search(r'(?:未定义|未识别|未知)(?:的)?(?:字段|指标|品类|地区|支付方式)', question):
        raise MetricPlanError('请先明确未识别的筛选条件或输出字段。')
    if re.search(_REMOVE_SUFFIX, question):
        raise MetricPlanError('请明确要清除的单个筛选字段，保留其他条件时请逐项说明。')
    if re.search(r'(?:取消|清除|去掉).{0,24}(?:筛选|条件|限制)',question):
        raise MetricPlanError('清除筛选请明确使用“不限定州/订单状态/支付方式/订单支付总额”，避免把取消筛选误当成排除该值。')
    for clear in _CLEAR_FILTER.finditer(question):
        if re.search(r'(?:不是|并非|不要|不用|并不|不)\s*$', question[:clear.start()]):
            raise MetricPlanError('清除筛选的表述含否定，请明确保留还是清除该字段。')
        if _CLEAR_LIST.match(question, clear.end()):
            raise MetricPlanError('请逐项写明要清除的字段，例如“不限客户州，不限订单状态”。')
    if _CLEAR_MARKER.search(_CLEAR_FILTER.sub(' ', question)):
        raise MetricPlanError('请明确要清除的已定义筛选字段。取消时间限制时可指定全部历史。')
    cleared = _cleared_fields(question)
    seller = re.search(r'卖家|商家|卖方|(?<![A-Za-z])seller(?:s)?(?:_state|_city)?(?![A-Za-z])',question,re.I)
    if (seller and re.search(r'州|地区|城市|state|city',question,re.I)) or re.search(r'发货地|发货州|发货城市',question):
        raise MetricPlanError('当前地区字段仅表示客户州，卖家地区和发货地口径尚未定义，请确认统计对象。')
    if seller or re.search(r'商户|店铺', question):
        raise MetricPlanError('当前未定义卖家维度和卖家订单归属，无法按商家筛选、分组或排名。')
    filters=[];spans=[];or_filters=[]
    for match in _KEEP_AMOUNT_BOUND.finditer(question):
        if re.search(r'(?:不|不要|不用|无需|取消)\s*$', question[:match.start()]):
            raise MetricPlanError('请明确是否清除金额门槛。')
        spans.append(match.span())
    payment_exclusion_grains = set()
    def add(field,op,value,start,end):
        item={'field':field,'op':op,'value':value}
        if item not in filters:filters.append(item)
        spans.append((start,end))
    for match in _ORDER_RECORD_MIN.finditer(question):
        if re.search(r'(?:不|不要|并非|并不|无需|不应|不能|不是)\s*$', question[:match.start()]):
            raise MetricPlanError('请明确每单支付记录数的下限。')
        token = match[1] or match[2]
        value = token if token.isdigit() else str(_NUMERALS[token])
        add('order_record_count','gte',value,*match.span())

    def negation(start,end,payment=False,region=False,category=False):
        before=question[:start];after=question[end:]
        markers=r'排除|剔除|去掉|不计入|不包含|不包括|不含|不为|不是|除去|除了|除|非'
        if payment:
            markers=r'(?:不|未|没有|没|并非|不是)(?:再)?(?:使用|采用|通过|用)|without|not\s+using|'+markers
            if _PAYMENT_RECORD_NOUN.match(after):
                markers=_PAYMENT_RECORD_ABSENCE+'|'+markers
        if region:markers=r'不属于|不在|并非来自|不是来自|不来自|非来自|'+markers
        if category:markers=r'不等于|!=|<>|'+markers
        left=re.search(r'(?:'+markers+r')\s*[\'"“]?\s*$',before,re.I)
        right=re.match(r'\s*[\'"”]?(?:州)?\s*(?:以外|之外|除外)',after)
        if payment or region or category:
            subject='品类' if category else '地区' if region else '支付方式'
            # Prove local polarity; an unknown or nested negative is not an
            # affirmative match merely because the payment enum was found.
            prefix=re.split(r'[，,。；;？?]',before)[-1]
            if payment:
                # “不同的订单” denotes distinct orders, not a negated payment method.
                prefix = re.sub(_DISTINCT_ORDER_USE + r'$', ' ', prefix)
            if left and re.search(r'(?:不|未|没|并非|不是)(?:再)?(?:使用|采用|通过|用|排除|包含|包括)?\s*$',before[:left.start()]):
                raise MetricPlanError(subject+'存在多重否定，请明确包含还是排除。')
            unresolved=r'(?:不|未|没|非|!=|<>|\bnot\b)[^\d，,。；;？?]{0,12}$' if payment or category else r'(?:不|未|没|非).{0,8}(?:属于|来自|位于|排除|包含|包括)\s*$'
            if not left and re.search(unresolved,prefix,re.I):
                raise MetricPlanError(subject+'的否定条件未被完整识别，请明确包含或排除。')
        return bool(left or right),left.start() if left else start,end+right.end() if right else end

    def add_payment(value, start, end, comparison_excludes=False):
        predicate_start = start
        if re.search(r'(?:只|仅|仅仅)(?:有|使用|用|采用|通过)\s*$', question[:start]):
            raise MetricPlanError('“只有”一种支付方式与至少一笔匹配不同，当前请明确是否允许混合支付。')
        negative, start, end = negation(start, end, payment=True)
        grain = None
        record = _PAYMENT_RECORD_NOUN.match(question, end)
        if record:
            prefix = question[:start]
            marker = question[start:predicate_start].strip(" \t'\"“")
            if _PAYMENT_RECORD_ABSENCE_END.fullmatch(marker):
                if comparison_excludes or _PAYMENT_RECORD_RESTRICTED.search(prefix) or prefix.rstrip().endswith('有'):
                    raise MetricPlanError('支付记录的“不存在”条件不支持与否定比较或含糊表述叠加，请明确要排除的支付方式。')
                grain = 'orders'
            elif _PAYMENT_RECORD_ABSENCE_END.search(prefix):
                raise MetricPlanError('支付记录的“不存在”条件不支持与否定比较叠加，请明确要排除的支付方式。')
            else:
                present = _PAYMENT_RECORD_PRESENCE.search(prefix)
                if (_PAYMENT_RECORD_RESTRICTED.search(prefix)
                        or present and _PAYMENT_RECORD_RESTRICTED.search(prefix[:present.start()])
                        or not present and _PAYMENT_RECORD_COUNT.search(prefix)):
                    raise MetricPlanError('支付记录的笔数、“只有”或不确定条件尚未定义，请明确是否至少有一笔匹配记录。')
                if present:
                    grain = 'records'
                    start = present.start()
            if grain:
                end = record.end()
        if negative and comparison_excludes:
            raise MetricPlanError('支付方式存在多重否定，请明确包含还是排除。')
        excluded = negative or comparison_excludes
        if excluded:
            payment_exclusion_grains.add(grain)
        add('payment_type', 'ne' if excluded else 'eq', value, start, end)

    categories=catalog.get('filter_fields',{}).get('category',{}).get('values',[])
    assignment=r'(?:商品)?品类\s*(不等于|不是|不为|!=|<>|等于|为|是|=)\s*[\'"“]?([A-Za-z][A-Za-z0-9_]*)[\'"”]?'
    for match in re.finditer(assignment,question,re.I):
        value=match[2].casefold()
        if value not in categories:raise MetricPlanError('商品品类未定义，请使用数据中的原始品类代码，不能猜测翻译。')
        negative,start,end=negation(match.start(),match.end(),category=True)
        excluded=match[1] in ['不等于','不是','不为','!=','<>']
        if negative and excluded:raise MetricPlanError('品类存在多重否定，请明确包含还是排除。')
        add('category','ne' if negative or excluded else 'eq',value,start,end)
    if categories:
        pattern=r'(?<![A-Za-z0-9_])(?:'+'|'.join(map(re.escape,sorted(categories,key=len,reverse=True)))+r')(?![A-Za-z0-9_])'
        for match in re.finditer(pattern,question,re.I):
            if any(a<=match.start() and match.end()<=b for a,b in spans):continue
            value=match[0].casefold()
            if value=='pcs' and (re.search(r'(?:单位(?:为|是)?|units?)\s*[:：=]?\s*$',question[:match.start()],re.I)
                                 or re.match(r'\s*为单位',question[match.end():])):
                continue
            if '品类' not in question:
                raise MetricPlanError('请明确该原始代码是否用于商品品类筛选，例如“商品品类为代码”。')
            negative,start,end=negation(match.start(),match.end(),category=True)
            suffix=re.match(r'\s*[\'"”]?\s*(?:商品)?品类',question[end:])
            add('category','ne' if negative else 'eq',value,start,end+(suffix.end() if suffix else 0))
    assignments = list(_STATE_ASSIGNMENT.finditer(question))
    includes_state = False
    for match in assignments:
        state = _assigned_state(match, catalog['states'])
        if state is None:
            # _state handles invalid state context separately from other filters.
            spans.append(match.span())
            continue
        negative, start, end = negation(*match.span(), region=True)
        excluded = match['op'] in _STATE_NOT_EQUAL
        if negative and excluded:
            raise MetricPlanError('地区条件存在多重否定，请明确包含还是排除。')
        if negative or excluded:
            add('state', 'ne', state, start, end)
        else:
            includes_state = True
    for match in re.finditer(r'('+_STATE_CODE+r')(?:\s*州)?', question):
        state = match[1].upper()
        if state not in catalog['states'] or any(a.start() <= match.start() < a.end() for a in assignments):
            continue
        negative, start, end = negation(*match.span(), region=True)
        if negative:
            add('state', 'ne', state, start, end)
        else:
            includes_state = True
    if includes_state and any(item['field'] == 'state' for item in filters):
        raise MetricPlanError('州代码的包含与排除条件冲突，请明确一个地区范围。')
    status_alias={'delivered':'delivered','已送达':'delivered','canceled':'canceled','cancelled':'canceled','已取消':'canceled',
                  'shipped':'shipped','已发货':'shipped','unavailable':'unavailable','invoiced':'invoiced','processing':'processing','created':'created','approved':'approved'}
    status_pattern=r'(?:订单状态|状态|status)\s*(不是|不为|不等于|!=|<>|is\s+not|is|not|等于|为|是|=)\s*[\'"“]?(已送达|已取消|已发货|[a-z_]+)[\'"”]?'
    for match in re.finditer(status_pattern,question,re.I):
        value=status_alias.get(match[2].casefold())
        if value is None:raise MetricPlanError('未知订单状态，请使用已定义的状态值。')
        add('order_status','ne' if re.sub(r'\s','',match[1]).casefold() in ['不是','不为','不等于','!=','<>','isnot','not'] else 'eq',value,match.start(),match.end())
    if re.search(r'(?:尚未|还未|没有|没|未|待)\s*发货\s*的?\s*订单', question):
        raise MetricPlanError('未发货涉及物流历史，请明确要筛选的当前订单状态。')
    plain_alias = {**status_alias, '取消':'canceled'}
    status_names = '|'.join(map(re.escape, sorted(plain_alias, key=len, reverse=True)))
    english_negative = r'(?:not|non|never|without)[\s_-]+'
    status_word = re.compile(r'(?<![A-Za-z_])(?:' + english_negative + r')?(?:' + status_names + r')(?![A-Za-z_])', re.I)
    status_orders = re.compile(
        status_word.pattern + r'(?:\s*(?:以及|和|与|及|、)\s*' + status_word.pattern + r')*\s*的?\s*订单', re.I
    )
    has_plain_status = False
    for phrase in status_orders.finditer(question):
        tokens = list(status_word.finditer(question, phrase.start(), phrase.end()))
        if all(any(a <= token.start() and token.end() <= b for a,b in spans) for token in tokens):
            continue
        if len(tokens)>1:
            raise MetricPlanError('当前请明确一个订单状态，多状态分别统计需要拆分查询。')
        token = tokens[0]
        english_prefix = re.match(english_negative, token[0], re.I)
        alias = token[0][english_prefix.end():] if english_prefix else token[0]
        value = plain_alias[alias.casefold()]
        if value=='delivered' and not english_prefix:
            continue  # Delivered count is also a separate output measure.
        negative,start,end = negation(*token.span())
        before_status = question[:token.start()]
        unperformed = re.search(r'(?:尚未|还未|没有|没|未)\s*被?\s*$',before_status)
        if unperformed or english_prefix:
            if value!='canceled':
                raise MetricPlanError('该描述涉及订单过程，请明确当前状态的包含或排除关系。')
            if negative or (unperformed and english_prefix):
                raise MetricPlanError('订单状态包含多重否定，请明确包含还是排除。')
            negative = True
            if unperformed:start = unperformed.start()
        double_marker = r'(?:不是|并非|不|未|没有|没|非)\s*$|(?<![A-Za-z_])' + english_negative + r'$'
        if negative and re.search(double_marker,question[:start],re.I):
            raise MetricPlanError('订单状态包含多重否定，请明确包含还是排除。')
        if not negative and re.search(r'(?:不(?:属于|处于|会)?|非)\s*被?\s*$',before_status):
            raise MetricPlanError('订单状态的否定未确认，请明确当前状态的包含或排除关系。')
        add('order_status','ne' if negative else 'eq',value,start,end)
        has_plain_status = True
    if has_plain_status:
        if re.search(r'取消率|占比?|比例|比率',question):
            raise MetricPlanError('状态子集与比例的分母需要分别确认。查询整体取消率请使用订单取消率。')
        all_status = 'order_status' in cleared or re.search(r'全部状态|所有状态',question)
        parallel_total = re.search(r'(?:全部|所有)订单(?:数|量)',question) and re.search(r'分别|以及|和|与|、',question)
        if all_status or parallel_total:
            raise MetricPlanError('指定状态与全部状态是不同统计范围，请拆分查询。')
    for match in re.finditer(r'(?:尚未送达|未送达|没有送达|非已送达|不是已送达|非delivered|排除已送达)(?=的?订单)',question,re.I):
        add('order_status','ne','delivered',match.start(),match.end())
    for match in re.finditer(r'已送达|(?<![a-z_])delivered(?![a-z_])',question,re.I):
        negative,start,end=negation(match.start(),match.end())
        if negative:add('order_status','ne','delivered',start,end)
    for assignment in _PAYMENT_ASSIGNMENT.finditer(question):
        op = ' '.join(assignment['op'].casefold().split())
        if op not in _PAYMENT_EQ | _PAYMENT_NE:
            raise MetricPlanError('支付方式的比较方式仅支持等于或不等于一个已定义值。')
        value_start = assignment.end()
        quote = {"'": "'", '"': '"', '“': '”'}.get(question[value_start:value_start + 1])
        quote_width = 1 if quote else 0
        match = _PAYMENT_TOKEN.match(question, value_start + quote_width)
        if not match or (quote and question[match.end():match.end() + 1] != quote):
            raise MetricPlanError(_UNKNOWN_PAYMENT)
        value = _payment_value(match)
        end = match.end() + quote_width
        if not _PAYMENT_VALUE_END.match(question, end):
            raise MetricPlanError(_UNKNOWN_PAYMENT)
        add_payment(value, assignment.start(), end, comparison_excludes=op in _PAYMENT_NE)
    for match in _PAYMENT_TOKEN.finditer(question):
        if any(start <= match.start() and match.end() <= end for start, end in spans):
            continue
        add_payment(_payment_value(match), match.start(), match.end())
    if len(payment_exclusion_grains) > 1:
        raise MetricPlanError('同一问题同时指定了支付记录和整单的排除条件，请分别查询。')
    operators={'不低于':'gte','不少于':'gte','大于等于':'gte','至少':'gte','>=':'gte',
               '不能超过':'lte','不超过':'lte','不高于':'lte','小于等于':'lte','至多':'lte','<=':'lte',
               '不等于':'ne','!=':'ne','<>':'ne','超过':'gt','高于':'gt','大于':'gt','>':'gt',
               '不足':'lt','低于':'lt','少于':'lt','小于':'lt','<':'lt','等于':'eq','=':'eq'}
    op_pattern='|'.join(re.escape(v) for v in sorted(operators,key=len,reverse=True))
    amount_label='(?:'+_RECORD_AMOUNT+'|'+_ORDER_AMOUNT+')'
    numeric=(r'(?P<operator>'+op_pattern+r')\s*(?P<number>-?\d+(?:\.\d+)?)(?:\s*(?P<currency>BRL|USD|CNY|美元|人民币|元))?'
             r'(?![0-9A-Za-z_.%％]|,\d|\s*(?:[笔十百千万亿兆€£¥￥$]|(?:欧|日|港|澳|加|韩|新加坡)元|英镑))')
    first=re.compile(r'(?P<label>'+amount_label+r')\s*'+numeric,re.I)
    following=re.compile(r'\s*(?:或者|或|\bOR\b|\|\|)\s*(?:(?P<label>'+amount_label+r')\s*)?'+numeric,re.I)
    continuation = re.compile(r'\s*(?:并且|且|又|同时|并)\s*' + numeric, re.I)
    and_connector=r'(?:并且|且|同时|以及|\bAND\b)'
    def numeric_filter(match,field):
        suffix=re.match(r'\s+([A-Za-z]+)',question[match.end():])
        if (match['currency'] and match['currency'].upper() not in ['BRL','元']
                or suffix and suffix[1].casefold() not in ['or','and']):
            raise MetricPlanError('金额阈值仅支持来源币种BRL，请确认币种及完整数字。')
        try:number=Decimal(match['number'])
        except InvalidOperation:raise MetricPlanError('金额阈值无效，请使用数字。') from None
        if not 0<=number<=Decimal('1000000000000'):raise MetricPlanError('金额阈值需在0到1万亿BRL之间。')
        return {'field':field,'op':operators[match['operator']],'value':format(number,'f')}
    consumed=0
    for match in first.finditer(question):
        if match.start()<consumed:continue
        field='payment_record_value' if re.fullmatch(_RECORD_AMOUNT,match['label']) else 'order_payment_total'
        conditions=[numeric_filter(match,field)];end=match.end();start=match.start()
        while True:
            child=following.match(question,end)
            if not child:break
            other=field if not child['label'] else 'payment_record_value' if re.fullmatch(_RECORD_AMOUNT,child['label']) else 'order_payment_total'
            if other!=field:raise MetricPlanError('OR组合目前要求同一金额字段，不能跨订单与支付记录粒度。')
            conditions.append(numeric_filter(child,field));end=child.end()
        if len(conditions)>1:
            if or_filters or len(conditions)>4:raise MetricPlanError('当前仅支持一个含2到4项比较的同字段OR组合。')
            before=question[:start].rstrip()
            opened=bool(before and before[-1] in '(（')
            closed=re.match(r'\s*([)）])',question[end:])
            if opened:
                if not closed or (before[-1],closed[1]) not in [('(',')'),('（','）')]:raise MetricPlanError('OR条件括号未完整匹配，请明确分组。')
                start=len(before)-1;end+=closed.end()
            elif closed:raise MetricPlanError('OR条件括号范围不明确，请只对金额比较组加括号。')
            if not opened and (re.search(and_connector+r'$',before,re.I) or re.match(r'\s*'+and_connector,question[end:],re.I)):
                raise MetricPlanError('OR与AND混用时请明确括号分组。')
            or_filters=conditions;spans.append((start,end))
        else:
            add(field,conditions[0]['op'],conditions[0]['value'],start,end)
            # Ellipsis is valid only immediately after a bound with the same
            # subject. Do not attach a naked comparator to a disjunction.
            while child := continuation.match(question,end):
                if re.match(r'\s*(?:或者|或|\bOR\b|\|\|)', question[child.end():], re.I):
                    raise MetricPlanError('OR与AND混用时请明确括号分组。')
                bound = numeric_filter(child,field)
                add(field,bound['op'],bound['value'],child.start(),child.end())
                end=child.end()
        consumed=end
    remaining=list(question)
    for start,end in spans:remaining[start:end]=' '*(end-start)
    remaining=''.join(remaining)
    # “或更多” belongs to the threshold only inside a complete order-count phrase.
    # Keep the original text for metric selection, and validate all residual predicates.
    remaining_check = _MULTIPAY_ORDERS.sub(' ', remaining)
    if remaining_check != remaining:
        remaining_check = _MULTIPAY_DEFINITION.sub(' ', remaining_check)
        if re.search(r'[两二三四五六七八九十多\d]种(?:支付|付款)方式', remaining_check):
            raise MetricPlanError('不同支付方式数不等于支付记录笔数，请明确订单计数条件。')
    if '分期' in remaining_check:
        raise MetricPlanError('支付记录笔数与分期数不同，当前未定义分期指标。')
    if _UNRESOLVED_PAYMENT_COUNT.search(remaining_check):
        raise MetricPlanError('支付笔数条件未明确，请确认是否要查至少两笔支付记录的已送达订单数。')
    for field in _PAYMENT_COLUMNS.finditer(remaining):
        if not re.match(r'\s*(?:$|[，,。；;？?呢、和与及]|以及|分别|(?:是|为)?多少)', remaining[field.end():]):
            raise MetricPlanError('请明确查询支付记录总笔数，还是按每单笔数筛选订单。')
    if _SOLD_ITEMS.search(remaining) and re.search(r'平均|人均|每单|每[张个笔]?订单|(?:未|没(?:有)?|不)(?:卖出|卖|售出|销售)', remaining):
        raise MetricPlanError('已售商品件数不表示每单平均值或未售库存，请明确统计口径。')
    if remaining_check != remaining:
        if any(_CONFLICTING_COUNT_PREFIX.search(remaining, 0, m.start()) for m in _MULTIPAY_ORDERS.finditer(remaining)):
            raise MetricPlanError('支付笔数条件冲突，请明确是否统计至少两笔支付记录的已送达订单数。')
        if 'order_status' in cleared or re.search(r'全部状态|所有状态', question):
            raise MetricPlanError('多笔支付订单数仅定义已送达范围，请明确订单状态。')
        # An explicit reference to the same counted cohort in the display
        # clause does not introduce a second order-count measure.
        remaining_check = re.sub(r'(?:这类|该类|此类)订单(?:数(?:量)?|量)', ' ', remaining_check)
        if re.search(r'金额|总额|支付额|笔数', remaining_check) or _output_mentions(remaining_check, question, filters, catalog):
            raise MetricPlanError('多笔支付订单数不能作为其他指标的筛选条件，请分别查询。')
    if _RECORD_PAYMENT_AVERAGE.search(remaining):
        raise MetricPlanError('平均单笔支付额与支付客单价的分母不同，请明确查询支付记录金额合计或支付客单价。')
    if re.search(_MEAN_PER_ORDER + r'(?:多少|几|的)?(?:笔|条|次)', remaining):
        raise MetricPlanError('平均每单支付笔数尚未定义，请明确查询支付记录笔数或支付客单价。')
    if re.search(r'多少\s*(?:美元|人民币|欧元|英镑|日元|港币|(?!(?:BRL|GMV))[A-Z]{3}(?![A-Z]))', remaining, re.I):
        raise MetricPlanError('金额只支持来源币种 BRL，未定义汇率换算。')
    if (re.search(r'多少\s*(?:' + _BRL_UNIT + ')', remaining, re.I)
            and not any(m in {'gmv','payments','aov'} for _,_,m in _output_mentions(remaining,question,filters,catalog))):
        raise MetricPlanError('BRL 只能用于金额指标，请确认要查询的金额。')
    if (re.search(rf'(?:支付|付款)(?:记录)?的?{_PAYMENT_TALLY}订单', remaining)
            or re.fullmatch(r'\s*(?:那(?:么)?[，,\s]*)?(?:有?(?:多少|几)笔|笔数)呢?[。？?]?\s*', remaining)):
        raise MetricPlanError('请明确统计支付记录笔数还是去重订单数。')
    if '取消率' in remaining and re.search(r'已送达的?订单(?!数|量)', remaining):
        raise MetricPlanError('取消率分母包含全部状态，请解除已送达范围，或单独列出已送达订单数。')
    if (re.search(r'(?:商品)?品类\s*(?:不等于|不是|不为|!=|<>|等于|为|是|=|为空|缺失|未分类)',remaining)
            or re.search(r'[A-Za-z][A-Za-z0-9_]*\s*(?:商品)?品类',remaining)):
        raise MetricPlanError('品类筛选未被完整识别或值未定义，请明确一个原始品类代码及包含或排除关系。')
    if re.search(r'或者|或|\bOR\b|\|\|',remaining_check,re.I):raise MetricPlanError('OR组合未被完整识别；目前仅支持同一金额字段的相邻比较，请明确字段、数字与分组。')
    if re.search(amount_label+r'\s*(?:'+op_pattern+r')',remaining,re.I):raise MetricPlanError('金额阈值需使用合法数字，当前表达未被完整识别。')
    if re.search(r'(?:'+op_pattern+r')\s*(?:-?\d|[一二两三四五六七八九十百千万])',remaining_check,re.I):
        raise MetricPlanError('存在未支持的阈值筛选：目前仅支持用数字表示订单支付总额比较，请明确字段、粒度和阈值。')
    if re.search(r'(?:使用|采用|通过)\s*[A-Za-z_][A-Za-z0-9_]*\s*支付|PayPal|支付宝|微信支付|现金支付',remaining,re.I):
        raise MetricPlanError(_UNKNOWN_PAYMENT)
    if re.search(r'(?:订单状态|status)\s*(?:不是|不为|为|是|=)\s*\S',remaining,re.I):raise MetricPlanError('订单状态条件未被完整识别，请明确已定义的状态。')
    for field in ['state','order_status','payment_type','category']:
        if len([f for f in filters if f['field']==field])>1:raise MetricPlanError(('品类' if field=='category' else '同一字段')+'存在多个或冲突筛选，目前请明确一个值和包含/排除关系。')
    amount_fields={f['field'] for f in filters+or_filters}
    if {'order_payment_total','payment_record_value'}<=amount_fields:raise MetricPlanError('订单总额与单笔金额条件跨粒度，当前请拆分查询。')
    if amount_fields&{'order_payment_total','payment_record_value'} and not any(f['field']=='order_status' for f in filters):
        reuse = ('order_status' not in cleared
                and not re.search(r'全部状态|所有状态', question)
                and {'field':'order_status','op':'eq','value':'delivered'} in previous_filters)
        if '已送达' not in question:
            if 'payment_record_value' in amount_fields:
                if not (reuse and (_RELATIVE_MONTH.search(question) or _SAME_SCOPE.search(question)
                                   or _NARROW_RECORD.search(question) or re.search(_ORDER_REFERENCE, question))):
                    raise MetricPlanError('单笔支付阈值仅支持已送达支付记录粒度，请明确已送达。')
            elif not (reuse and (re.search(_ADDED_FILTERS, question) or re.search(_ORDER_REFERENCE, question))):
                raise MetricPlanError('订单支付总额仅对已送达订单定义，请明确已送达状态。')
        filters.append({'field':'order_status','op':'eq','value':'delivered'})
    if (any(f['field']=='payment_type' for f in filters) and '已送达' in remaining
            and 'order_status' not in cleared and not re.search(r'全部状态|所有状态',question)):
        item={'field':'order_status','op':'eq','value':'delivered'}
        if item not in filters:filters.append(item)
    remaining=_CLEAR_FILTER.sub(' ', remaining)
    # Inspect the residual output *after* consuming legitimate predicates.
    # An order amount threshold is not a request to allocate payment totals.
    error = _item_allocation_error(remaining)
    if error:
        raise MetricPlanError(error)
    return filters,remaining,or_filters,next(iter(payment_exclusion_grains), None)


def _output_mentions(text,question,filters,catalog):
    candidates=[(match.start(),match.end(),'payments') for match in _WHOLE_ORDER_AMOUNT.finditer(text)
                if not match['unspecified']]
    candidates.extend((m.start(), m.end(), 'aov') for m in _ORDER_PAYMENT_AVERAGE.finditer(text))
    # Record counts must win over the generic “多少笔” order-count shorthand.
    row_counts = [match.span() for match in _PAYMENT_ROWS.finditer(text)]
    row_counts.extend(match.span('count') for match in _PAYMENT_COLUMNS.finditer(text))
    candidates.extend((start, end, 'payment_records') for start, end in row_counts)
    candidates.extend((m.start(), m.end(), 'items') for m in _SOLD_ITEMS.finditer(text))
    candidates.extend((m.start(), m.end(), 'buyers') for m in _BUYER_COUNT.finditer(text))
    # A per-order threshold is the existing multiple-payment order measure.
    candidates.extend((match.start(), match.end(), 'multipay_orders') for match in _MULTIPAY_ORDERS.finditer(text))
    if _MULTIPAY_ORDERS.search(question):
        candidates.extend((m.start(), m.end(), 'multipay_orders') for m in re.finditer(
            r'(?:这类|该类|此类)订单(?:数(?:量)?|量)', text))
    if any(f['field']=='payment_type' for f in filters):
        candidates.extend((match.start(), match.end(), 'payments') for match in re.finditer(
            r'(?:这些|上述|该类|这些支付|上述支付)记录的?(?:金额|支付额)(?:合计|总计|加起来)?', text))
    if row_counts:
        # An amount ellipsis can refer back to a payment tally across one
        # clause boundary, never past a new subject or a negation.
        for _, end in row_counts:
            amount = _TALLY_AMOUNT.match(text, end)
            if amount:
                candidates.append((*amount.span('amount'), 'payments'))
        candidates.extend((match.start(), match.end(), 'payments') for match in re.finditer(r'合计金额|金额合计', text))
    count_metric='orders' if any(f['field']=='order_status' for f in filters) or '已送达' not in question else 'delivered_orders'
    candidates.extend((m.start(), m.end(), count_metric) for m in re.finditer(_DISTINCT_ORDER_COUNT, text))
    names={re.split(r'[（(，,]',label,maxsplit=1)[0]:metric for metric,label in _metric_labels(catalog).items()}
    names.update({'售出件数':'items', '卖出件数':'items', '售出商品数量':'items',
                  '去重成交买家人数':'buyers', '去重成交客户人数':'buyers', '买家去重数':'buyers',
                  '订单支付均值':'aov', '下单量':count_metric, '订单总数':count_metric,
                  '订单数':count_metric,'订单数量':count_metric,'订单量':count_metric,'商品成交额':'gmv','GMV':'gmv',
                  '售出商品件数':'items','商品销量':'items',
                  '准时送达率':'on_time_rate','按时送达率':'on_time_rate','按时交付率':'on_time_rate',
                  '去重成交买家数':'buyers','去重成交客户数':'buyers','支付金额合计':'payments',
                  '成交买家去重数':'buyers','成交客户数':'buyers','订单取消率':'cancel_rate','单笔支付金额合计':'payments',
                  '支付记录金额合计':'payments','支付记录金额':'payments',
                  '已送达订单数':'delivered_orders','已送达订单量':'delivered_orders',
                  '全部状态订单量':'orders','全部状态订单数':'orders','所有状态订单量':'orders','所有状态订单数':'orders',
                  '所有状态下单量':'orders','全部状态下单量':'orders',
                  '全部订单量':'orders','全部订单数':'orders'})
    candidates.extend((m.start(),m.end(),'delivered_orders') for m in re.finditer(
        r'已送达的?订单的?(?:总数|总量|数量)',text))
    if not re.search(r'每单|平均|人均', text):
        names['商品件数'] = 'items'
    if re.search(r'按(?:支付|付款)方式|各(?:种)?(?:支付|付款)方式', question):
        names['支付金额'] = names['付款金额'] = names['金额合计'] = 'payments'
    if row_counts or any(f['field'] in ('payment_type', 'payment_record_value') for f in filters):
        names['合计金额'] = names['金额合计'] = 'payments'
    for name,metric in names.items():
        for match in re.finditer(re.escape(name),text,re.I):candidates.append((match.start(),match.end(),metric))
    for match in re.finditer(r'订单(?:数(?:量)?|量)|(?:订单|订单记录)(?:共有|共|有|一共|总共)?多少|多少(?:笔|单|个)(?:订单)?|几(?:笔|单)(?:订单)?',text):
        candidates.append((match.start(),match.end(),count_metric))
    if any(f['field'] in ['payment_type','payment_record_value'] for f in filters):
        for match in re.finditer(r'支付(?:记录)?(?:的)?金额(?:合计)?|金额合计',text):candidates.append((match.start(),match.end(),'payments'))
    selected=[]
    for start,end,metric in sorted(candidates,key=lambda v:(-(v[1]-v[0]),v[0])):
        if any(start<b and end>a for a,b,_ in selected):continue
        if _NEGATED_OUTPUT.search(text[:start]):continue
        selected.append((start,end,metric))
    return sorted(selected)


def _order_clause(remaining):
    directions = list(_ORDER_DIRECTION.finditer(remaining))
    if len(directions) != 1:
        raise MetricPlanError('请明确一个排序方向。当前支持单指标排序或同方向的分组列排序。')
    cue = directions[0]
    descending = cue.lastgroup == 'desc'
    if descending and re.search(r'最低|最少', remaining):
        raise MetricPlanError('降序与最低名次的方向冲突。')
    if not descending and re.search(r'最高|最多', remaining):
        raise MetricPlanError('升序和最高名次的方向冲突，请确认排序方向。')
    extra_order = (r'(?:再|其次)\s*按|(?:按(?:照)?|以)[^，,。；;？！?]{1,30}(?:排序|排列)'
                   r'|次级排序|第二排序|并列[^，。]{0,12}(?:全部|一起|都保留|不截断)')
    if re.search(extra_order, remaining[cue.end():]):
        raise MetricPlanError('次级排序或并列扩展尚未定义，请确认主排序字段和固定条数。')

    clause = re.split(r'[，,。；;？?]', remaining[:cue.start()])[-1]
    if re.search(r'不要|不需要|无需|不按|取消(?:按|排序)', clause):
        raise MetricPlanError('排序方向包含否定，请直接写明需要的字段和方向。')
    markers = list(re.finditer(r'按照|按|以|统计|汇总|查询|展示|列出|返回', clause))
    marker = markers[-1] if markers else None
    subject = re.sub(r'\s*(?:排序|排列)\s*$', '', clause[marker.end() if marker else 0:]).strip()
    mask_start = 0
    if marker:
        mask_start = marker.start() if marker[0] in {'按','按照','以'} else marker.end()
    suffix = re.match(r'\s*(?:排序|排列)', remaining[cue.end():])
    end = cue.end() + (suffix.end() if suffix else 0)
    group_text = remaining[:cue.start()-len(clause)+mask_start] + ' ' + remaining[end:]
    return subject, descending, group_text


def _explicit_order(question, remaining, filters, catalog):
    explicit = _ORDER_DIRECTION.search(remaining)
    named_columns = re.search(r'(?:依次|按顺序)(?:给我|给出|列出?|返回)|(?:返回|列出)(?=[^，。；？?]{1,30}[、和与])', remaining)
    if not explicit and not _RANKED_DIMENSION.search(remaining) and not named_columns:
        return None, remaining, [], []
    aliases = {'商品件数':'items','商品额':'gmv','成交额':'gmv','件数':'items','支付金额':'payments',
               '下单月':'month', '人数':'buyers'}
    if _PAYMENT_ROWS.search(remaining) or any(f['field']=='payment_record_value' for f in filters):
        aliases['笔数'] = 'payment_records'
    if not _BUYER_COUNT.search(remaining):
        aliases.pop('人数')
    if '支付' in question or any(f['field'] in {'payment_type','payment_record_value'} for f in filters):
        aliases['金额合计'] = 'payments'
    separator = r'以及|[、，,和与及]'

    def field_id(name):
        name = re.sub(r'^(?:其中|相应的?|对应的?|各自的?|该(?:方式|品类)的?)', '', name)
        name = re.sub(r'^(?:此|这|该)(?:一|种|个)?(?:支付|付款)方式的?', '', name)
        name = re.sub(r'^(?:当月|本组|符合条件的)(?=去重|成交|支付|金额|笔数|订单|买家)', '', name)
        if name in _DIMENSION_NAMES:
            return _DIMENSION_NAMES[name]
        # Freight is excluded by definition for item GMV only.
        if re.fullmatch(r'(?:不含|不计|扣除)运费的?(?:商品成交额|GMV)', name, re.I):
            return 'gmv'
        if name in aliases:
            return aliases[name]
        if name == '金额':
            amounts = {m for _,_,m in _output_mentions(remaining, question, filters, catalog)
                       if m in {'gmv','payments','aov'}}
            if re.search(r'商品额|(?<![均单])成交额', remaining):
                amounts.add('gmv')
            return next(iter(amounts)) if len(amounts) == 1 else None
        return next((m for start,end,m in _output_mentions(name, question, filters, catalog)
                     if start == 0 and end == len(name)), None)

    ordering, group_text = None, remaining
    if explicit:
        subject, descending, group_text = _order_clause(remaining)
        if not subject:
            bound = _RANKED_DIMENSION.search(remaining)
            if bound:
                before_rank = _output_mentions(remaining[:bound.start()],question,filters,catalog)
                if len(before_rank) == 1:
                    start, end, _ = before_rank[0]
                    subject = remaining[start:end]
        # Resolve an abbreviated key against other output mentions only.
        # The sort expression cannot introduce its own evidence. The final
        # projection check below still rejects a hidden key.
        short_keys = {'销量': {'items'}, '单量': {'orders', 'delivered_orders'},
                      '客单价': {'aov'}, '买家数': {'buyers'}, '客户数': {'buyers'}}
        if subject in short_keys:
            visible = {m for _, _, m in _output_mentions(group_text, question, filters, catalog)}
            match = short_keys[subject] & visible
            keys = [next(iter(match))] if len(match) == 1 else [None]
        else:
            keys = [field_id(part.strip()) for part in re.split(separator, subject)]
        if (keys == ['orders'] and {'field':'order_status','op':'eq','value':'delivered'} in filters
                and re.search(r'已送达的?订单(?:数|量)', group_text)):
            keys = ['delivered_orders']
        if None in keys or len(keys)>2 or len(set(keys))!=len(keys) or (len(keys)>1 and not set(keys)<=_DIMENSIONS):
            raise MetricPlanError('排序字段不明确。请指定一个已定义的指标或当前分组列。')
        if any(metric != keys[0] and re.match(r'\s*(?:排名\s*)?(?:最高|最多|最低|最少|前\s*[\d一二两三四五六七八九十])', remaining[end:])
               for _,end,metric in _output_mentions(remaining, question, filters, catalog)):
            raise MetricPlanError('入榜指标与排序字段冲突。请确认本次排名采用的指标。')
        ordering = {'keys': keys, 'descending': descending}
    dims, metrics = [], []
    # “列出来” asks to display the result. “列出每种支付方式的…” describes a grouping.
    lists = re.split(r'返回|(?:依次|按顺序)给我|(?:依次|按顺序)?(?:列出|给出|(?<![排列一二三四五六七八九十\d])列(?!出|表|举))(?!\s*(?:来|每|各|前|[，,。；;！？?]|$))', group_text)
    if len(lists) > 1:
        projection = re.split(r'[。；;！？?]', lists[-1], 1)[0]
        # A counting unit can follow the list. Never strip an arbitrary suffix,
        # or a request for another measure would be silently dropped.
        projection = projection.rstrip(' ，,')
        # A validated rounding directive applies after aggregation. It
        # is neither a result column nor a way to hide an unknown column.
        if _rounding(projection) is not None:
            projection = re.sub(r'[，,]\s*(?:' + _ROUNDING.pattern + r')\s*$', '', projection)
        if _PAYMENT_ROWS.search(projection):
            projection = re.sub(r'[，,]\s*每[条笔](?:支付|付款)记录(?:算|计|记)(?:作|为)?[一1]笔\s*$', '', projection)
        if re.search(r'商品成交额|GMV', projection, re.I):
            projection = re.sub(r'[，,]\s*(?:(?:不含|不计|不包括)运费|运费不(?:计入|包含|计))\s*$', '', projection)
        # A ranked noun phrase may follow "列出". The dimension is
        # already bound by the rank, not itself another numeric measure.
        bound = _RANKED_DIMENSION.match(projection.strip())
        if bound:
            projection = _RANKED_DIMENSION.sub(lambda m: m['dimension'], projection, count=1)
            projection = re.sub(r'各(?:个)?(?:客户)?州的|各品类的|各月的', '', projection)
        columns = [field_id(part.strip()) for part in re.split(separator,projection) if part.strip()]
        dims = [col for col in columns if col in _DIMENSIONS]
        metrics = [col for col in columns if col not in _DIMENSIONS]
        if None in columns or len(set(columns))!=len(columns) or columns!=dims+metrics or len(dims)>2 or not 1<=len(metrics)<=3:
            raise MetricPlanError('返回列表含未识别、重复或未定义的列顺序。请先写分组列，再写一到三个已定义指标。')
    return ordering, group_text, dims, metrics


_ADDED_FILTERS = r'再加|追加|增加|新增|加上|叠加|添加'
_REUSE_FILTERS = rf'沿用|不变|其他条件|筛选条件|其中|{_ORDER_REFERENCE}|同一筛选|改查|改看|改为|改成|换成|{_ADDED_FILTERS}'
_SHORT_FOLLOWUP = re.compile(
    r'\s*(?P<then>那(?:么)?[，,\s]*)?'
    r'(?:按(?:客户州|下单月份|支付方式|付款方式|商品品类)(?:统计|汇总|分组)?[，,\s]*)?'
    r'(?P<output>[^，,。？?！!]+?)(?P<again>呢)?\s*[。？?！!]?\s*'
)
_ALL_STATES = re.compile(r'全国|(?:各(?:个)?|所有|全部)(?:巴西)?(?:客户)?州')


def _unlimited_state(question):
    return 'state' in _cleared_fields(question) or _ALL_STATES.search(question) is not None


def _short_followup(question, catalog):
    # Require a follow-up cue and a complete metric list. Do not interpret a
    # new question with its own predicates as a request to keep old ones.
    match = _SHORT_FOLLOWUP.fullmatch(question)
    if not match or not (match['then'] or match['again']):
        return False
    output = re.sub(r'(?:分别)?(?:是|为)?多少(?:\s*(?:' + _BRL_UNIT + r'))?$', '',
                    match['output'].strip(), flags=re.I)
    if re.fullmatch(_DISTINCT_ORDER_USE + _PAYMENT_TOKEN.pattern, output):
        return True
    ranked = _RANKED_DIMENSION.search(output)
    if ranked and ranked.end() == len(output):
        output = output[:ranked.start()]
    for part in re.split(r'以及|[和与及、]', output):
        name = part.strip()
        if name in {'金额合计', '合计金额'} and _PAYMENT_ROWS.search(output):
            continue
        if name.endswith('合计') and any(a == 0 and b == len(name)-2 and metric in {'gmv', 'payments'}
                                       for a,b,metric in _output_mentions(name, question, [], catalog)):
            continue
        if re.fullmatch(r'有多少(?:单|订单)|支付(?:记录)?的?金额(?:合计)?', name):
            continue
        if not any(a == 0 and b == len(name) for a,b,_ in _output_mentions(name, question, [], catalog)):
            return False
    return True


def _inherits_filters(question, specified_period, catalog, switch):
    return bool(switch or _KEEP_GROUPS.search(question) or _SAME_CATEGORY.search(question) or _SAME_METHOD.search(question)
                or _SAME_SCOPE.search(question) or _NARROW_RECORD.search(question) or re.search(_REUSE_FILTERS, question) or _KEEP_AMOUNT_BOUND.search(question)
                or _TIME_CHANGE.search(question) or _CLEAR_FILTER.search(question)
                or (specified_period is None and (_RELATIVE_MONTH.search(question) or _RECENT_MONTHS.search(question)
                                                  or _short_followup(question, catalog)
                                                  or re.search(r'(?:分开|拆开|分组|拆分)(?:来)?看', question))))


_PRESERVED_SLOT = (r'(?:客户州|地区|州|(?:日期|时间|地域|月份)(?:范围|口径)?|'
                   r'(?:支付|付款|金额|品类|订单状态)(?:条件|方式|门槛|限制|阈值|筛选)?)')
_PRESERVE_CLAUSE = re.compile(
    r'(^|[，,；;。])\s*' + _PRESERVED_SLOT + r'(?:(?:和|与|以及|、|及)' + _PRESERVED_SLOT + r')*'
    r'(?:均|都|仍)?(?:保持)?不变\s*(?=[，,；;。！？!?]|$)')


def _filtered_output(question, remaining, filters, catalog):
    # A confirmed carry-over clause may contain conjunctions between
    # filter names. Do not split those names into output columns.
    remaining = _PRESERVE_CLAUSE.sub(r'\1', remaining)
    # A trailing time basis is metadata, not a new output clause.
    remaining = re.sub(r'(?:按|以)(?:下单|订购|实际送达)(?:月份?|时间|日期)(?:来)?统计(?=\s*(?:$|[，,。；;？?]))', ' ', remaining)
    projection=re.split(r'改查|改为|改成|只查询|只查|只看|查询|统计|'+_ADDED_FILTERS+'|'+_TIME_CHANGE.pattern,remaining)[-1]
    tail=re.split(r'只返回|返回',projection)[-1]
    if _output_mentions(tail,question,filters,catalog):projection=tail
    mentions=_output_mentions(projection,question,filters,catalog)
    metrics=list(dict.fromkeys(m for _,_,m in mentions))
    if not metrics:raise MetricPlanError('筛选条件已识别，但输出指标不明确，请明确订单数、商品成交额、支付总额或支付客单价。')
    if len(metrics)>3:raise MetricPlanError('当前一次最多返回三个指标，请拆分输出列表，不能省略其中的指标。')
    # Every item in an explicit parallel output list must resolve. Unknown
    # items cause clarification instead of silently keeping the known subset.
    offset=0
    for separator in re.finditer(r'和|与|以及|及|、|$', projection):
        # A conjunction inside a recognized measure (e.g. “两笔及以上”) is not a column break.
        if any(a <= separator.start() < b for a, b, _ in mentions):
            continue
        end=separator.start()
        # A comma-delimited calendar / state / amount predicate before
        # the first requested field is not an anonymous projection.
        if (separator[0] == '、' and end < mentions[0][0]
                and re.fullmatch(r'[\s，,、。；;\w-]*(?:下单|送达|已送达|收货)', projection[offset:end])
                and re.search(r'[，,；;]', projection[separator.end():mentions[0][0]])):
            offset = separator.end()
            continue
        if not any(offset<=a<end for a,b,m in mentions) and re.search(r'[\u4e00-\u9fffA-Za-z]',projection[offset:end]):
            raise MetricPlanError('输出列表含未识别指标，请明确每一个输出名称，不能只返回其中部分。')
        offset=separator.end()
    return metrics


def _checked_filters(filters,catalog,view_key=None,metrics=None):
    definitions=catalog.get('filter_fields',{})
    if not isinstance(filters,list) or len(filters)>8:raise MetricPlanError('筛选条件格式或数量无效。')
    for field in ['state','order_status','payment_type','category']:
        if sum(isinstance(item,dict) and item.get('field')==field for item in filters)>1:
            raise MetricPlanError('同一枚举字段存在多个筛选，请明确包含、排除或替换关系。')
    for item in filters:
        if not isinstance(item,dict) or set(item)!={'field','op','value'}:raise MetricPlanError('筛选条件只能包含字段ID、操作符和值。')
        field=item['field'];op=item['op'];value=item['value']
        if not isinstance(field,str) or field not in definitions:raise MetricPlanError('筛选字段未定义。')
        rule=definitions[field]
        if not isinstance(op,str) or op not in rule['operators']:raise MetricPlanError('筛选操作符未定义。')
        if rule['type']=='enum':
            if not isinstance(value,str) or value not in rule['values']:raise MetricPlanError('筛选枚举值未定义。')
        elif not isinstance(value,str) or not re.fullmatch(r'\d+(?:\.\d+)?',value) or not 0<=Decimal(value)<=Decimal('1000000000000'):
            raise MetricPlanError('筛选金额必须为合法的非负数字。')
        if field=='order_record_count' and not re.fullmatch(r'[1-9]\d{0,5}',value):
            raise MetricPlanError('每单支付记录数门槛必须为正整数。')
        includes_delivered=(op=='eq' and value=='delivered') or (op=='ne' and value!='delivered')
        implicit_delivered=field=='order_status' and includes_delivered and view_key in ['items','payments']
        if view_key and view_key not in rule['views'] and not implicit_delivered:raise MetricPlanError('该筛选与当前指标粒度不兼容，请使用订单粒度或支付记录金额。')
        if field=='order_status' and not includes_delivered and view_key and metrics:
            if any(catalog['views'][view_key]['metrics'][m]['scope']=='delivered' for m in metrics):raise MetricPlanError('该金额或履约指标只对已送达订单定义，不能与当前非送达状态条件组合。')
        if field=='order_status' and metrics and 'cancel_rate' in metrics:
            raise MetricPlanError(_CANCEL_DENOMINATOR)
    if any(f['field']=='order_payment_total' for f in filters) and {'field':'order_status','op':'eq','value':'delivered'} not in filters:
        raise MetricPlanError('订单支付总额阈值只定义在已送达订单范围，不能取消或改为其他订单状态。')
    if any(f['field']=='payment_record_value' for f in filters) and {'field':'order_status','op':'eq','value':'delivered'} not in filters:
        raise MetricPlanError('单笔支付阈值仅支持已送达支付记录粒度，不能取消已送达范围。')
    if {'order_payment_total','payment_record_value'}<={f['field'] for f in filters}:raise MetricPlanError('订单与单笔金额筛选跨粒度，当前请拆分。')
    return filters


def _amount_range_possible(conditions):
    """Check one conjunction after field and Decimal validation, before SQL."""
    lower, upper = Decimal('-Infinity'), Decimal('Infinity')
    excluded = set()
    for item in conditions:
        if item['field'] not in {'order_payment_total', 'payment_record_value'}:
            continue
        op, value = item['op'], Decimal(item['value'])
        if op in {'gt', 'gte', 'eq'}:
            lower = max(lower, value)
        if op in {'lt', 'lte', 'eq'}:
            upper = min(upper, value)
        if op in {'lt', 'gt', 'ne'}:
            excluded.add(value)
    return lower < upper or (lower == upper and lower not in excluded)


def _checked_or_filters(or_filters,filters,catalog,view_key=None,metrics=None):
    if not isinstance(or_filters,list) or len(or_filters)>4 or len(or_filters)==1:raise MetricPlanError('OR条件需为2到4项同字段比较。')
    _checked_filters(filters+or_filters,catalog,view_key,metrics)
    if or_filters and (len({f['field'] for f in or_filters})!=1 or or_filters[0]['field'] not in ['order_payment_total','payment_record_value']):
        raise MetricPlanError('OR仅支持同一已定义金额字段。')
    # A single feasible branch suffices. Never intersect alternatives as AND.
    branches = (filters + [option] for option in or_filters) if or_filters else [filters]
    if not any(_amount_range_possible(branch) for branch in branches):
        raise MetricPlanError('金额筛选区间互斥，请确认上下限，或明确替换原条件。')
    return or_filters


def _merge_filter_parts(question,previous_filters,previous_or,filters,or_filters,state,previous_state):
    added = {item['field'] for item in filters + or_filters}
    if state:
        added.add('state')
    cleared = _cleared_fields(question)
    for clause in _PRESERVE_CLAUSE.finditer(question):
        # A payment measure is not evidence for an earlier payment predicate.
        if re.search(r'(?:付款|支付)条件', clause[0]):
            subjects = {'payment_type','order_payment_total','payment_record_value'}
            if (subjects & (added | cleared)
                    or not any(f['field'] in subjects for f in previous_filters + previous_or)):
                raise MetricPlanError('支付条件没有明确的前提或存在修改，请指定支付方式或金额门槛。')
    if _KEEP_AMOUNT_BOUND.search(question):
        bounds = {'order_payment_total', 'payment_record_value'}
        if bounds & (cleared | added) or not any(f['field'] in bounds for f in previous_filters + previous_or):
            raise MetricPlanError('请确认要沿用的金额门槛，不能缺少原始阈值或同时更改金额条件。')
    if (any(item['field'] == 'payment_record_value' for item in previous_filters + previous_or)
            and any(match['order_payment_total'] == '金额' for match in _CLEAR_FILTER.finditer(question))):
        raise MetricPlanError('请明确清除订单支付总额还是单笔支付记录金额。')
    if cleared & added:
        raise MetricPlanError('同一字段同时清除和指定条件，请明确最终筛选。')
    if _ALL_STATES.search(question):
        cleared.add('state')
    replaced = cleared | added
    if re.search(_ADDED_FILTERS,question):
        if re.search(r'改为|改成|换成|替换|取代',question):
            raise MetricPlanError('追加与替换同时出现，请明确保留旧条件还是替换该字段。')
        if previous_or and or_filters:
            raise MetricPlanError('追加第二个OR分组尚未定义，请合并为一个明确的金额OR组或拆分查询。')
        if added & cleared:
            raise MetricPlanError('同一字段同时清除和追加，请明确最终筛选条件。')
        excludes_state = any(f['field']=='state' for f in filters)
        if state and (previous_state and (state!=previous_state or excludes_state)
                      or any(f['field']=='state' for f in previous_filters)):
            raise MetricPlanError('追加地区与已有地区条件不一致，请明确替换地区或保留原地区。')
        replaced-=added
    merged=[f for f in previous_filters if f['field'] not in replaced]
    for item in filters:
        if item not in merged:merged.append(item)
    return merged,or_filters or [f for f in previous_or if f['field'] not in replaced]


# A method can select orders rather than rows, but only if both the
# membership condition and inclusion of the other tenders are explicit.
_TENDERS = r'(?:其他|其它|其余|所有|全部|各种|不同)(?:支付|付款|结算)?方式'
_INCLUDE_TENDERS = re.compile(
    rf'(?:包括|包含|含|计入|算入|加上|算上|纳入|合计)\s*(?:(?:同一|这些|上述|该|每笔)订单(?:内|中)?的?)?{_TENDERS}'
    rf'|{_TENDERS}[^，,。！？?；;]{{0,14}}?(?:也|都|均|一起|一并|全部|要)(?:要)?(?:计入|算入|计算|算上|加上|算|计|汇总|合计)'
)
_ORDER_MEMBERSHIP = re.compile(r'(?:使?用过?|采用过?|通过|支付方式为|含有|包含|有|存在)\s*$')


def _include_all_tenders(text, filters):
    """Never infer this grain from an earlier method filter or an amount alone."""
    if not _INCLUDE_TENDERS.search(text):
        return False
    methods = list(_PAYMENT_TOKEN.finditer(text))
    if len(methods) != 1 or not _ORDER_MEMBERSHIP.search(text[:methods[0].start()]):
        return False
    # Limit words modifying the requested output do not restrict how
    # the order was paid. Only remove the modifier immediately before a
    # recognized whole-order aggregate, never one attached to a method.
    order_amount = _requested_whole_order_amounts(text)
    if len(order_amount) == 1:
        cut = order_amount[0].start()
        prefix = re.sub(r'(?:只|仅)(?:想知道|需要|要|看|返回|展示|显示|查询|查)\s*$', '', text[:cut])
        text = prefix + text[cut:]
    if re.search(r'不|没|未|排除|剔除|只|仅|别|除外|以外|之外|分摊|扣除', text):
        return False
    return (any(f['field']=='payment_type' and f['op']=='eq' for f in filters)
            and ('已送达' in text or {'field':'order_status','op':'eq','value':'delivered'} in filters)
            and not re.search(r'所有状态|全部状态', text))


def _requested_whole_order_amounts(text):
    # A per-order amount inside a mean is the input to AVG, not a second SUM.
    text = _ORDER_PAYMENT_AVERAGE.sub(' ', text)
    return [match for match in _WHOLE_ORDER_AMOUNT.finditer(text) if not _NEGATED_OUTPUT.search(text[:match.start()])]


def _has_negative_payment_filter(filters):
    return any(item['field'] == 'payment_type' and item['op'] == 'ne' for item in filters)


def _negative_payment_grain(question, remaining, filters, or_filters, catalog, explicit_grain):
    """Establish what was excluded when a user explicitly set a payment method."""
    try:
        if policy_refusal(question, catalog) or _requested_whole_order_amounts(remaining):
            return None
        _, _, _, projected = _explicit_order(question, remaining, filters, catalog)
        outputs = projected or _filtered_output(question, remaining, filters + or_filters, catalog)
        if set(outputs) <= _RECORD_METRICS:
            _checked_or_filters(or_filters, filters, catalog, 'payments', outputs)
            return explicit_grain or 'records'
        if outputs in (['orders'], ['delivered_orders']) and {'field':'order_status','op':'eq','value':'delivered'} in filters:
            if explicit_grain == 'records':
                _checked_or_filters(or_filters, filters, catalog, 'payments', outputs)
            else:
                order_filters = [item for item in filters if item['field'] != 'payment_type']
                _checked_or_filters(or_filters, order_filters, catalog, 'orders', outputs)
            return explicit_grain or 'orders'
    except MetricPlanError:
        return None
    return None


def _group_text(text, period):
    # History and the current turn must agree on when a calendar cue
    # merely names the clock of a single aggregate.
    if _single_month(period):
        return re.sub(r'按(?:实际)?(?:下单|收货|签收|到货|送达)月份?统计(?=[，。；？！,;?!]|$)', ' ', text)
    return text


def _previous_scalar(source, filters, catalog):
    if source:
        question, remaining, period = source
        if not (policy_refusal(question, catalog) or _rank_limit(question)
                or _grouping_override(_group_text(question, period), catalog) or re.search(r'分组|分布|排名|排序', question)):
            metrics = _filtered_output(question, remaining, filters, catalog)
            if len(metrics) == 1:
                return metrics
    raise MetricPlanError('只更换时间或地区需要上一问有一个明确的汇总指标，请写明本次要查的指标。')


def _referenced_filters(question, source, filters, catalog):
    # A stand-alone delivered count is a measure. Only an explicit reference
    # to its orders can promote it to a population for a later predicate.
    record_refinement = bool(_NARROW_RECORD.search(question))
    if (not source or not (re.search(_ORDER_REFERENCE, question) or record_refinement)
            or any(f['field']=='order_status' for f in filters)
            or 'order_status' in _cleared_fields(question)
            or re.search(r'全部状态|所有状态', question)):
        return filters
    old, remaining, _ = source
    # Payment distributions use an explicitly delivered population.
    # Narrowing that distribution changes the row predicate, not its status.
    if (record_refinement and re.search(r'已送达的?订单', old)
            and _grouping_override(old, catalog) == ['payment_type']
            and not re.search(r'全部状态|所有状态|未送达|取消|不含已送达',old)
            and 'order_status' not in _cleared_fields(old) and not policy_refusal(old,catalog)):
        return [*filters, {'field':'order_status','op':'eq','value':'delivered'}]
    if (not re.search(r'已送达的?订单', old) or 'order_status' in _cleared_fields(old)
            or re.search(r'全部状态|所有状态|各州|按月|按年', old)):
        return filters
    # The metric parser may collapse two count mentions to a single ID.
    # A parallel total and delivered count is not an unambiguous cohort.
    outputs = _output_mentions(remaining, old, filters, catalog)
    if len(outputs) != 1 or outputs[0][2] != 'delivered_orders':
        return filters
    if _previous_scalar(source, filters, catalog) != ['delivered_orders']:
        return filters
    return [*filters, {'field':'order_status','op':'eq','value':'delivered'}]


_NEW_TOPIC = re.compile(r'^\s*(?:重新开始|另一个问题|新问题|换个话题|清空(?:之前的)?条件|不沿用(?:上次|之前)的?条件)(?:[：:，,。；;！!\s]|$)')
_KEEP_GROUPS = re.compile(
    r'(?:沿用|保持|继续用|保留|照用)(?:原来?|上次|之前|上[一]?问|刚才|相同)?的?(?:分组|分组维度|维度)'
    r'|(?:分组|分组维度|聚合维度)(?:依旧|不变|照旧|同上)')


def _topic_history(question, history):
    if _NEW_TOPIC.match(question):
        return []
    for pos in range(len(history)-1, -1, -1):
        if _NEW_TOPIC.match(history[pos]):
            return history[pos:]
    return history


def _prior_dimensions(history, catalog):
    # Reuse the most recent explicitly grouped request only. No model
    # inference, hidden sort key, previous output list or row cap is carried.
    for raw in reversed(history):
        text = _normalize_scope_terms(raw)
        if policy_refusal(text, catalog) or _rank_limit(text):
            break
        dims = _grouping_override(text, catalog)
        if dims:
            return dims
        if dims is not None or not _KEEP_GROUPS.search(text):
            break
    raise MetricPlanError('没有可沿用的明确分组，请重新指定分组维度。')


def _advance_filters(text, catalog, previous, prior_or, source, unresolved,
                     specified, switching, state, old_state, prior_cohort):
    # Commit a transition only after all references have been validated.
    # The active question and historical replay must clear the same fields.
    previous = _referenced_filters(text, source, previous, catalog)
    filters, remaining, alternatives, grain = _condition_parts(text, catalog, previous)
    specifies_method = any(f['field'] == 'payment_type' for f in filters)
    cohort = []
    if _inherits_filters(text, specified, catalog, switching):
        if unresolved:
            raise MetricPlanError('上一问的筛选条件未被确认，请重新明确完整筛选。')
        cohort = prior_cohort
        if (re.search(_ORDER_REFERENCE, text)
                and any(f['field']=='payment_record_value' for f in filters)
                and (_PAYMENT_ROWS.search(remaining) or _PAYMENT_COLUMNS.search(remaining))):
            # Only an explicitly selected, ungrouped and delivered population
            # can be carried across the order -> payment fact boundary.
            cohort = [f for f in previous if f['field']=='order_payment_total']
            if (not cohort or prior_or or alternatives or specified or switching or state
                    or _cleared_fields(text) or _unlimited_state(text)
                    or any(f['field'] not in {'order_status','order_payment_total'} for f in previous)
                    or _previous_scalar(source, previous, catalog) not in (['orders'], ['delivered_orders'])):
                raise MetricPlanError('请明确上一步已筛选的已送达订单范围，再统计这些订单的支付记录。')
            previous = [f for f in previous if f['field']!='order_payment_total']
        if cohort and (prior_or or alternatives or _cleared_fields(text) or specified or state or switching
                       or _unlimited_state(text) or _ALL_HISTORY.search(text) or _RELATIVE_MONTH.search(text)
                       or re.search(r'次月|翌月|次年|翌年|下期|下一期|当期|往[前后]', text)):
            raise MetricPlanError('跨粒度引用订单集合时不能同时更换范围，请重新指定订单筛选。')
        filters, alternatives = _merge_filter_parts(
            text, previous, prior_or, filters, alternatives, state, old_state)
    _check_references(text, filters)
    if cohort:
        _checked_or_filters([], cohort + [f for f in filters if f['field']=='order_status'], catalog, 'orders')
        if not any(f['field']=='payment_record_value' for f in filters):
            raise MetricPlanError('请明确要统计的支付记录及单笔金额条件。')
    return filters, remaining, alternatives, grain, specifies_method, cohort


def _item_allocation_error(text):
    # Payment rows have an order identifier but no item identifier. No
    # apportionment rule is part of the catalog. Item-price GMV is never
    # a substitute for the amount the customer paid.
    item_axis = re.search(r'品类|商品类别|商品明细|每件商品|每个商品|商品行|每种商品', text)
    payment = r'(?:支付|付款|实付|收款|实收)'
    money = re.search(payment + r'(?:记录)?的?(?:金额|总额|款项|额|客单价|多少钱)', text)
    allocation = re.search(r'分摊|分配|摊到|分到|分给|平摊|摊分', text)
    if item_axis and (money or (allocation and re.search(payment, text))):
        return '支付明细没有商品行关联及分摊规则，不能把支付金额按商品或品类分配。请改查商品成交额。'
    return None


def resolve_scope(question, history, catalog):
    if catalog.get('kind')=='fact-v1':
        return _facts().resolve(question,history,catalog)
    # Replay a named removal through the same field and conflict checks as “不限…”.
    history = _topic_history(question, history)
    precision = _rounding(question)
    month_selection = _MONTH_SELECTION.search(question)
    question = _normalize_scope_terms(question)
    if ('延误单量' in question and re.search(r'(?:当天|当日).{0,6}(?:算|视为)(?:延误|延迟|逾期|晚到)', question)):
        raise MetricPlanError('预计送达日当天签收属于准时，不能改为延误。')
    if re.search(r'(?:未|不|无|没有|非)延误单量|(?:延误|延迟|逾期|晚到)(?:超过|大于|至少|\d)|晚于(?:预计|承诺)', question):
        raise MetricPlanError('延误单量仅支持实际收货日严格晚于预计日的订单，不支持其他日期比较或天数门槛。')
    unsupported_rank = _group_ranking_refusal(question)
    if unsupported_rank:
        raise MetricPlanError(unsupported_rank)
    # Reuse the dimension-last ranking grammar only for one explicit measure.
    ranked_question = _DIMENSION_FIRST_RANK.search(question)
    if ranked_question:
        measure = ranked_question['measure']
        if not any(a == 0 and b == len(measure) for a,b,_ in _output_mentions(measure, question, [], catalog)):
            raise MetricPlanError('请明确用于排名的单个指标和排序方向。')
        count = ranked_question['lead_count'] or ranked_question['count']
        question = _DIMENSION_FIRST_RANK.sub(
            lambda m: f"{measure}{m['degree']}的{count}个{m['dimension']}", question, count=1)
    previous_period=None;previous_state=None;previous_basis='purchase';previous_filters=[];previous_or=[];previous_error=False
    previous_period_unconfirmed = False
    previous_all_history = False
    previous_state_unconfirmed = False
    previous_payment_exclusion_grain = None
    previous_cohort = []
    previous_output = None
    for old in history:
        old = _normalize_scope_terms(old)
        try:
            historical_basis = _date_basis(old)
        except MetricPlanError:
            historical_basis = None
            previous_basis = None
        specified_period = None
        old_turn = _month_turn(old, previous_period_unconfirmed)
        old_scope_only = _scope_only(old, old_turn, previous_period)
        try:
            specified_period, old_period = _period_parts(old, previous_period, old_turn, catalog)
        except MetricPlanError:
            previous_period = None
            previous_period_unconfirmed = True
            previous_all_history = False
        else:
            if old_period is not None or _ALL_HISTORY.search(old):
                previous_period = old_period
                previous_period_unconfirmed = False
                previous_all_history = old_period is None
        old_state_error=False
        try:old_state=_state(old,catalog['states'])
        except MetricPlanError:old_state=None;old_state_error=True
        try:
            if policy_refusal(old, catalog):
                raise MetricPlanError('不能沿用缺失的数据或不支持的口径。')
            old = _contextual_turn(old, previous_filters + previous_or, previous_output, catalog)
            previous_filters, old_remaining, previous_or, old_payment_grain, specifies_method, previous_cohort = _advance_filters(
                old, catalog, previous_filters, previous_or, previous_output, previous_error,
                specified_period, old_turn or old_scope_only, old_state, previous_state, previous_cohort)
            previous_error = False
            if not old_scope_only:
                previous_output = old, old_remaining, previous_period
            if not _has_negative_payment_filter(previous_filters):
                previous_payment_exclusion_grain = None
            elif specifies_method:
                previous_payment_exclusion_grain = _negative_payment_grain(
                    old, old_remaining, previous_filters, previous_or, catalog, old_payment_grain)
        except MetricPlanError:
            previous_filters=[];previous_or=[];previous_error=True
            previous_cohort=[]
            previous_output = None
            previous_payment_exclusion_grain = None
        if any(f['field']=='state' for f in previous_filters):old_state=None;previous_state=None
        if old_state_error:previous_state_unconfirmed=True
        elif old_state is not None:
            previous_state=old_state
            previous_state_unconfirmed=False
        elif _unlimited_state(old):
            previous_state=None
            previous_state_unconfirmed=False
        if historical_basis is not None:
            previous_basis = historical_basis
    question = _contextual_turn(question, previous_filters + previous_or, previous_output, catalog)
    turn = _month_turn(question, previous_period_unconfirmed)
    scope_only = _scope_only(question, turn, previous_period)
    specified_period, period = _period_parts(question, previous_period, turn, catalog)
    all_history = bool(_ALL_HISTORY.search(question))
    if period is None and not all_history:
        if previous_period_unconfirmed:
            raise MetricPlanError('上一问的时间范围尚未确认，请给出明确的时间起止或指定全部历史。')
        period = previous_period
    state=_state(question,catalog['states'])
    # A non-existent time axis cannot be repaired by resolving a filter.
    basis = _date_basis(question) or previous_basis
    filters, remaining, or_filters, payment_exclusion_grain, specifies_payment, cohort = _advance_filters(
        question, catalog, previous_filters, previous_or, previous_output, previous_error,
        specified_period, turn or scope_only, state, previous_state, previous_cohort)
    cleared = _cleared_fields(question)
    unlimited_state = _unlimited_state(question)
    if previous_state_unconfirmed and state is None and not unlimited_state:
        raise MetricPlanError('上一问的地区筛选尚未确认，请明确有效客户州或不限定客户州。')
    if re.search(r'同一个?月|该月', question) and not _single_month(period):
        raise MetricPlanError('请明确指代的单个年月。')
    if re.search(r'这个州|该州|同一州', question) and not (state or previous_state and not unlimited_state):
        raise MetricPlanError('请指定要沿用的单个客户州。')
    excluded=any(f['field']=='state' for f in filters)
    if turn and re.search(r'全部状态|所有状态', question) and any(f['field']=='order_status' for f in filters):
        raise MetricPlanError('全部状态与已有订单状态筛选冲突，请明确取消状态和关联门槛，或保留原筛选。')
    if excluded:state=None
    elif state is None and not unlimited_state:state=previous_state
    if basis is None:
        raise MetricPlanError('上一问的日期口径尚未确认。请明确按下单时间或实际送达日期。')
    if period is None and not (all_history or previous_all_history) and (
        re.search(r'沿用|不变|刚才|上面|仍用',question) or _short_followup(question, catalog)
    ):
        raise MetricPlanError('没有已确认的历史时间范围，请补充年月。')
    rank_limit = _rank_limit(question)
    ordering, group_text, projected_dims, projected_metrics = _explicit_order(question, remaining, filters, catalog)
    group_source = _group_text(group_text if ordering else question, period)
    grouping = [] if scope_only else _grouping_override(group_source, catalog)
    if grouping is None and group_source != (group_text if ordering else question) and not (
            projected_dims or ordering or rank_limit or re.search(r'分组|分布|明细', question)):
        grouping = []
    ranked = _RANKED_DIMENSION.search(remaining)
    if ordering and rank_limit and not ranked:
        ranked = re.search(r'前\s*[\d一二两三四五六七八九十]+\s*个?\s*(?P<dimension>' + _DIMENSION_TERM + r')', remaining)
    if ranked:
        target = _DIMENSION_NAMES[ranked['dimension']]
        if grouping is not None and grouping != [target]:
            raise MetricPlanError('排名对象和分组不一致，请明确一个全局排名维度。')
        grouping = [target]
    if month_selection:
        if not ordering or rank_limit is None or grouping not in (None, ['month']):
            raise MetricPlanError('月份排名需要明确按月分组和排序指标，不能使用其他分组。')
        grouping = ['month']
    keep_groups = _KEEP_GROUPS.search(question)
    if keep_groups:
        inherited = _prior_dimensions(history, catalog)
        if (grouping is not None and grouping != inherited) or (projected_dims and projected_dims != inherited):
            raise MetricPlanError('沿用分组和新指定的分组冲突，请明确所需维度。')
        grouping = inherited
    if projected_dims and not ordering:
        if grouping is not None and set(grouping) != set(projected_dims):
            raise MetricPlanError('分组与列出的维度不一致，请确认分组范围。')
        grouping = projected_dims
    if ordering:
        if projected_dims:
            if grouping is not None and set(grouping)!=set(projected_dims):
                raise MetricPlanError('返回分组列与指定分组不一致，请确认分组范围。')
            grouping = projected_dims
        keys = ordering['keys']
        if keys[0] in _DIMENSIONS:
            if rank_limit is not None:
                raise MetricPlanError('取前N名需要按输出指标排名。分组列排序可返回完整分布。')
            if grouping is None:
                grouping = keys
            if not set(keys)<=set(grouping):
                raise MetricPlanError('排序字段必须是本次分组列，请确认分组和排序字段。')
        elif projected_metrics and keys[0] not in projected_metrics:
            raise MetricPlanError('排序字段必须出现在本次输出指标中。请确认返回列。')
    outputs_with_positions = _output_mentions(remaining, question, filters + or_filters, catalog)
    mentions = {metric for _, _, metric in outputs_with_positions}
    # “已送达订单数” can be a measure without a status predicate. Referring to
    # those orders as a population would still narrow the rate's denominator.
    if ('cancel_rate' in mentions and 'order_status' not in cleared and previous_output
            and re.search(_ORDER_REFERENCE, question) and re.search(r'已送达的?订单', previous_output[0])):
        raise MetricPlanError(_CANCEL_DENOMINATOR)
    if keep_groups and not projected_metrics:
        projected_metrics = _filtered_output(question, remaining, filters + or_filters, catalog)
    if scope_only:
        projected_metrics = _previous_scalar(previous_output, filters + or_filters, catalog)
        mentions = set(projected_metrics)
        grouping = []
    elif turn and not ordering and rank_limit is None and grouping is None:
        projected_metrics = _filtered_output(question, remaining, filters + or_filters, catalog)
        grouping = []
    if '取消单量' in question and (not re.search(r'全部状态|所有状态', question)
            or 'orders' not in mentions or filters or or_filters or basis != 'purchase'
            or re.search(r'已送达|未送达|仅限|只算|不含|不包括|排除', question)):
        raise MetricPlanError('请同时明确全部状态下单总量和其中的取消单量，不能混用状态筛选。')
    if ('late_orders' in mentions and grouping == ['month'] and _single_month(period)
            and re.search(r'按实际(?:送达|到货|收货)月统计', question)
            and not (projected_dims or ordering or rank_limit or re.search(r'分组|分月|月份|各月', question))):
        grouping = []
    if 'late_orders' in mentions or 'cancelled_orders' in mentions:
        projected_metrics = projected_metrics or _filtered_output(question, remaining, filters + or_filters, catalog)
    if 'multipay_orders' in mentions:
        source = previous_output[0] if scope_only else question
        status = next((f for f in filters if f['field']=='order_status'), None)
        delivered = (status['op']=='eq' and status['value']=='delivered') if status else '已送达' in source
        if not delivered:
            raise MetricPlanError('多笔支付订单数仅定义已送达范围，请明确订单状态。')
        if grouping is None and not ordering and not rank_limit and _single_month(period):
            grouping = []
    if ranked and not ordering and mentions:
        # A later “返回” clause can add output columns but cannot change
        # the measure responsible for admitting rows into the top N.
        keys = {m for _, end, m in outputs_with_positions if end <= ranked.start()} or mentions
        if len(keys) != 1:
            raise MetricPlanError('请明确用于排名的单个指标和排序方向。')
        if (projected_dims and projected_dims != grouping) or (projected_metrics and not keys <= set(projected_metrics)):
            raise MetricPlanError('排名分组和指标必须与输出列表一致。')
        ordering = {'keys': list(keys), 'descending': True}
    category_filter=any(f['field']=='category' for f in filters)
    if grouping is None and rank_limit is None and not ordering and (category_filter or state and period and _DATE_BASIS_TERMS.search(question)):
        # Fixed category or date/state predicates do not request extra output
        # columns. A single summary row may contain multiple measures.
        without_basis = re.sub(r'(?:按(?:照)?|以)\s*(?:'+_DATE_BASIS_TERMS.pattern+r')', ' ', question)
        if mentions and not re.search(r'按|各|每|逐|分组|分布|分别|明细|排名|前|最高|最低',without_basis):
            grouping = []
    payment_filter=any(f['field']=='payment_type' for f in filters)
    record_filter=any(f['field']=='payment_record_value' for f in filters+or_filters)
    payment_group=grouping is not None and 'payment_type' in grouping
    if payment_group and mentions & {'gmv', 'items'}:
        raise MetricPlanError('支付方式与商品明细之间没有金额或件数分摊规则，不能按支付方式统计商品成交额或件数。')
    if 'on_time_rate' in mentions and any(
            f['field'] == 'order_status' and ((f['value'] == 'delivered') != (f['op'] == 'eq')) for f in filters):
        raise MetricPlanError('准时交付率仅对有实际送达日期的已送达订单定义，当前订单状态不支持该履约指标。')
    payment_rows = 'payment_records' in mentions
    if cohort and (not payment_rows or not record_filter or payment_filter or basis!='purchase'):
        raise MetricPlanError('请明确已选订单内单笔支付的统计范围及笔数。')
    per_order = any(f['field']=='order_record_count' for f in filters)
    if per_order:
        if (not payment_filter or payment_group or record_filter or payment_rows or or_filters
                or not mentions <= {'orders','delivered_orders','items'} or category_filter
                or {'field':'order_status','op':'eq','value':'delivered'} not in filters
                or payment_exclusion_grain=='records'
                or ('items' in mentions and not re.search(_ORDER_REFERENCE, question))):
            raise MetricPlanError('每单支付笔数门槛仅支持按支付方式选出的已送达订单数及这些订单的商品件数。')
        if grouping is None and not ordering and not rank_limit:
            grouping = []
    if payment_rows and grouping is None and rank_limit is None and not ordering:
        # A model-invented GROUP BY would suppress the (0, NULL) empty aggregate.
        grouping = []
    payment_context=payment_filter or payment_group or payment_rows
    whole_order_amounts=_requested_whole_order_amounts(remaining)
    membership = bool(whole_order_amounts and payment_filter and not (record_filter or payment_group or payment_rows)
                      and mentions == {'payments'} and _include_all_tenders(question, filters))
    if whole_order_amounts and (payment_context or record_filter) and not membership:
        if payment_filter and not (record_filter or payment_group):
            raise MetricPlanError('按支付方式筛选后的整单金额尚未定义。请查询该方式的支付记录金额，或不限定支付方式后查询整单金额。')
        raise MetricPlanError('按支付记录筛选或分组后的整单金额尚未定义。请查询匹配的支付记录金额，'
                              '或移除当前生效的单笔金额筛选、支付方式筛选及支付方式分组后查询整单金额。')
    if (payment_context or record_filter) and (basis=='delivery' or period and len(period[0])==10):
        raise MetricPlanError('支付方式视图仅定义下单月份，未提供日级或送达日期字段；请改用下单月份范围。')
    measure_question = _CLEAR_FILTER.sub(' ', question) if cleared else question
    result={'period':period,'state':state,'date_basis':basis,'rank_limit':rank_limit,
            'grouping_override':grouping,'metric_hint':_literal_metric(measure_question,catalog)}
    if cohort:
        result['order_predicates'] = cohort
    if per_order:
        result['per_order_selection'] = True
    if precision is not None:
        result['precision'] = precision
    if any(not match['unspecified'] for match in whole_order_amounts):result['whole_order_amount']=True
    if membership:
        result['payment_membership'] = True
    order_item_total = 'items' in mentions and any(f['field']=='order_payment_total' for f in filters+or_filters)
    if (membership or order_item_total) and grouping is None and not ordering and rank_limit is None:
        # Do not let the model turn a requested scalar into a distribution.
        result['grouping_override'] = []
    if ordering:result['ordering']=ordering
    if filters:
        outputs=projected_metrics or _filtered_output(question,remaining,filters+or_filters,catalog)
        _checked_or_filters(or_filters,filters,catalog,metrics=outputs)
        result['filters']=filters
        if or_filters:result['or_filters']=or_filters
        result['metric_hint']=outputs[0] if len(outputs)==1 else None
        if len(outputs)>1:result['metric_hints']=outputs
        if category_filter and any(m not in ['gmv','items'] for m in outputs):
            raise MetricPlanError('商品品类筛选仅支持商品成交额和已售商品件数，订单数及支付指标涉及不同粒度，请拆分查询。')
        if payment_filter and not (per_order and outputs==['items']) and not set(outputs) <= _RECORD_METRICS | {'orders', 'delivered_orders'}:
            raise MetricPlanError('支付方式筛选仅支持支付记录金额、笔数或去重订单数，未定义相应客单价或商品成交额。')
        if payment_filter and len(outputs)>1 and any(m in ['orders','delivered_orders'] for m in outputs):
            raise MetricPlanError('支付方式订单计数请单独查询；同时查询金额需先明确支付记录金额还是这些订单的全部支付额。')
        if record_filter and not set(outputs) <= _RECORD_METRICS:
            raise MetricPlanError('单笔金额筛选当前只汇总匹配支付记录金额和笔数，订单计数或订单总额涉及不同粒度，请拆分。')
    elif not projected_metrics:
        if len(mentions)>3:raise MetricPlanError('当前一次最多返回三个指标，请拆分输出列表，不能省略其中的指标。')
        masked_metric = cleared and _literal_metric(question, catalog) != result['metric_hint']
        if len(mentions)>=2 or payment_rows or 'multipay_orders' in mentions or 'order_status' in cleared or masked_metric:
            result['metric_hints']=_filtered_output(question,remaining,[],catalog)
            result['metric_hint']=None
    if not projected_metrics and len(mentions) == 1 and ordering and ordering['keys'][0] in mentions:
        projected_metrics = list(mentions)
    if projected_metrics:
        result['metric_hints'] = projected_metrics
        result['metric_hint'] = projected_metrics[0] if len(projected_metrics)==1 else None
        if grouping is None and not rank_limit and not re.search(r'分组|分别按|分布|按.+?拆分', question):
            result['grouping_override'] = []
    if payment_context:
        count_source = previous_output[0] if scope_only else question
        result['payment_count_scope']='delivered' if '已送达' in count_source or {'field':'order_status','op':'eq','value':'delivered'} in filters else None
        if 'order_status' in cleared or re.search(r'全部状态|所有状态',question):result['payment_count_scope']=None
        if payment_rows and result['payment_count_scope'] is None:
            raise MetricPlanError('支付记录笔数仅支持已送达订单，请明确已送达状态。')
        if result.get('metric_hint') in ['orders','delivered_orders'] and result['payment_count_scope'] is None:
            raise MetricPlanError('支付方式订单计数目前仅包含已送达订单，请明确已送达状态。')
    if _has_negative_payment_filter(filters):
        if not specifies_payment:
            payment_exclusion_grain = previous_payment_exclusion_grain
            if payment_exclusion_grain is None:
                raise MetricPlanError('上一问的支付方式排除条件口径未确认。请重新明确要排除支付记录，还是排除使用过该方式的订单。')
        if payment_exclusion_grain is not None:
            result['payment_exclusion_grain'] = payment_exclusion_grain
    return result


# No after-sales event ledger exists in these views. A matching order count
# would silently drop the requested population even with a valid SQL plan.
_AFTER_SALES_EVENT = re.compile(
    r'(?<!切)换货(?!币)|退换(?:申请|记录|商品|订单|次数|率)|返修|补发(?:货|商品|订单|申请|记录)'
    r'|(?:售后|保修|维修)(?:申请|记录|工单|请求|次数|单量)'
)
_REFUND_TRANSFER = re.compile(
    r'(?:退(?:还|回|付)?|返还)了?(?:(?:(?:给|到|至)了?)?(?:买家|买方|客户|顾客|消费者|用户)'
    r'|(?:的|多少)?(?:款项|货款|金额|钱款|钱|总额))'
)


def policy_refusal(question, catalog):
    if catalog.get('kind')=='fact-v1':
        return _facts().refusal(question,catalog)
    text=question.casefold()
    # Missing predicate sources must block both a requested breakdown
    # and a count filtered on that predicate, even if the count exists.
    if re.search(r'快递(?:公司|商|服务商)|(?:承运|物流|运输|配送)(?:人|商|公司|服务商)', text):
        return '样本没有快递公司或承运商字段，无法按物流商筛选或分组。'
    if re.search(r'(?:信用|征信|授信)(?:的)?(?:等级|评级|评估分|评分|分数?(?!期|析|布))|征信记录|(?<![a-z])credit[ _-]?score(?![a-z])', text):
        return '样本没有信用评分、征信或授信信息，无法据此筛选或分组。'
    if re.search(r'评价|评分|好评|差评|评论|星级|[一二三四五1-5]星', text):
        return '样本缺少评价和评分记录，无法按星级筛选订单。'
    if re.search(r'佣金|平台(?:费|抽成|扣点)', text):
        return '未提供平台佣金和收费明细，无法核算或分摊这些费用。'
    if '退货' in text:
        return '样本缺少退货申请、退货时间和退款流水，无法确定有关订单或金额。'
    if re.search(r'广告(?:支出|费|投入|花费|投放金额)|营销(?:支出|费|投入)|推广费|获客成本|投放成本', text):
        return '样本缺少广告费、推广费用和营销渠道归因记录，无法计算营销支出或获客成本。'
    if (not (re.search(r'所有状态|全部状态', text) and _CANCEL_PART.search(text))
            and re.search(r'所有状态|全部状态|总订单数|订单总数|下单总数', text)
            and re.search(r'(?:多少|几)单(?:后来|被|已)?取消|取消(?:了|的)?(?:多少|几)单', text)):
        return '总订单数与取消单量需要分开查询，不能用取消率代替取消订单数。'
    if re.search(r'同比|环比|增长率',question):return '当前未定义同比、环比或增长率口径，请明确两个比较期间与计算规则。'
    unsupported_rank = _group_ranking_refusal(question)
    if unsupported_rank:return unsupported_rank
    for key in ['write','refund','profit','inventory','fx']:
        policy=catalog['unavailable'][key]
        if key=='fx' and re.search(r'美元|欧元|港币|英镑', text):
            return '样本金额以 BRL 计，缺少汇率数据，无法换算为其他币种。'
        if key=='refund' and _AFTER_SALES_EVENT.search(text):
            return '样本缺少换货、返修与补发等售后申请记录，无法识别相关订单，不能用全部订单代替。'
        if key=='refund' and _REFUND_TRANSFER.search(text):return policy['message']
        if any(word.casefold() in text for word in policy['words']):return policy['message']
    # A discourse marker introduces an edit. It is not an as-of timestamp.
    # Keep every independent live/relative marker in the rest of the text.
    question = re.sub(r'(^|[，。！？；,;?!])\s*(?:现在|当前)(?=\s*(?:改为|改成|改看|改查|换成|切换到|换到|重新按))',
                      r'\1', question)
    live=catalog['unavailable']['live']
    if any(w in question for w in live['words']) and ('实时' in question or _period(question) is None):return live['message']
    return None


def planner_task(question, history, catalog, scope=None):
    if catalog.get('kind')=='fact-v1':
        return _facts().task(question,history,catalog,scope)
    history = _topic_history(question, history)
    metrics=_metric_labels(catalog)
    compiler_fields={'metric_hint','whole_order_amount','payment_exclusion_grain','payment_membership'}
    filters={k:v for k,v in scope.items() if k not in compiler_fields} if scope is not None else None
    task={'current_question':question,'confirmed_filters':filters,'confirmed_output_metric':scope.get('metric_hint') if scope and scope.get('filters') else None,'recent_user_questions':history[-3:],'available_metrics':metrics,
      'dimensions':{'state':'客户州','month':'月份','category':'商品品类','payment_type':'支付方式'},
      'dimension_metrics':{d:sorted({m for v in catalog['views'].values() if d in v['dimensions'] for m in v['metrics']})
                           for d in ['state','month','category','payment_type']},
      'rules':['metrics仅包含当前问题要求的数值列，按用户要求顺序排列，数量1到3。',
               'confirmed_output_metric非空时必须使用该指标；金额阈值是筛选条件，不是要求输出的金额。confirmed_filters中的filters由程序编译，不能丢弃或改写。',
               'dimensions数量0到2，按返回列顺序选择同粒度维度。具体某月或某州是筛选，不是分组。',
               '合计、单值、汇总的dimensions=[]，top=null，sort_by=null。',
               '排序不改变输出列顺序。逐一对应用户“返回”后要求的数值列；按金额排序不表示金额列先输出。',
               '排名的top与sort_by必须按所选指标；月份升序可设置sort_by=month，或者保持null。',
               '历史问题只供理解追问。不要继承上一问的分组、排名或输出指标。',
               '使用available_metrics与dimensions中的ID。不输出表名、字段名、SQL或未定义ID。'],
      'format':{'metrics':['指标ID'],'dimensions':[],'top':None,'sort_by':None,'unsupported':None},
      'unsupported_codes':list(catalog['unavailable'])}
    if scope and scope.get('metric_hints'):
        task['confirmed_output_metrics']=scope['metric_hints']
        task['rules'].insert(1,'confirmed_output_metrics是完整且有序的输出列表，必须全部保留，不能只返回其中一项。')
    if scope and scope.get('grouping_override') and scope.get('metric_hints'):
        task['format']['dimensions'] = list(scope['grouping_override'])
        task['format']['metrics'] = list(scope['metric_hints'])
        task['rules'].insert(0, '已确认的分组列只能放入dimensions，数值列只能放入metrics，保留各自顺序。')
    if scope and scope.get('ordering'):
        task['format']['sort_by'] = scope['ordering']['keys'][0]
        task['format']['top'] = scope['rank_limit']
        task['rules'].insert(0, 'sort_by 只能是一个指标或维度 ID 字符串，不附加排序方向，不使用数组。方向由程序处理。')
    return task


def _align_projection(plan, scope, available, catalog):
    # Role correction is a permutation, not completion. Both projections
    # must be confirmed and each supplied identifier must occur once.
    metrics = scope.get('metric_hints')
    dims = scope.get('grouping_override')
    if (not metrics or not dims or not 1 <= len(metrics) <= 3 or not 1 <= len(dims) <= 2
            or not all(isinstance(plan[k], list) for k in ('metrics', 'dimensions'))):
        return
    supplied = plan['metrics'] + plan['dimensions']
    expected = metrics + dims
    if (len(supplied) != len(expected)
            or not all(isinstance(key, str) for key in supplied)
            or set(supplied) != set(expected) or len(set(supplied)) != len(supplied)
            or not set(metrics) <= available - _DIMENSIONS or not set(dims) <= _DIMENSIONS - available):
        return
    if set(plan['metrics']) != set(metrics):
        order = scope.get('ordering')
        if (plan['top'] is not None and plan['top'] != scope.get('rank_limit')
                or order and plan['sort_by'] is not None and plan['sort_by'] != order['keys'][0]):
            raise MetricPlanError('分组与指标错位且排名要求冲突，请重新生成计划。')
        if not any(set(dims) <= set(view['dimensions']) and set(metrics) <= set(view['metrics'])
                   for view in catalog['views'].values()):
            raise MetricPlanError('分组与指标没有共同的数据粒度，不能自动调整。')
        plan['metrics'], plan['dimensions'] = list(metrics), list(dims)


def _repair_plan_shape(plan, scope):
    # Rebox only values independently confirmed by the user's scope.
    # Unknown identifiers, expressions and contradictory directions must
    # still reach strict validation unchanged. Never synthesize missing keys.
    for key, confirmed in (('metrics', scope.get('metric_hints') or [scope.get('metric_hint')]),
                           ('dimensions', scope.get('grouping_override'))):
        raw = plan[key]
        if isinstance(raw, str) and confirmed == [raw]:
            plan[key] = [raw]
    if (isinstance(plan['top'], str) and type(scope.get('rank_limit')) is int
            and plan['top'] == str(scope['rank_limit'])):
        plan['top'] = scope['rank_limit']
    order = scope.get('ordering')
    if not order or len(order['keys']) != 1:
        return
    key = order['keys'][0]
    value = plan['sort_by']
    if value == [key]:
        plan['sort_by'] = key
    elif isinstance(value, str):
        tagged = re.fullmatch(r'([a-z_]+)\s+((?i:asc|desc))', value)
        if tagged and tagged[1] == key and (tagged[2].lower() == 'desc') == order['descending']:
            plan['sort_by'] = key


def _unique_plan_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate key')
    return fields


def parse_plan(raw, catalog, scope=None):
    raw=raw.strip()
    if raw.startswith('```'):raw=re.sub(r'^```(?:json)?\s*','',raw).removesuffix('```').strip()
    try:p=json.loads(raw, object_pairs_hook=_unique_plan_fields)
    except (ValueError,TypeError) as error:raise MetricPlanError('指标计划不是合法JSON。') from error
    if catalog.get('kind')=='fact-v1':
        return _facts().plan(p,catalog,scope)
    keys={'metrics','dimensions','top','sort_by','unsupported'}
    if not isinstance(p,dict) or set(p)-keys:raise MetricPlanError('指标计划包含未授权的SQL/字段。')
    for optional in ['top','sort_by','unsupported']:p.setdefault(optional,None)
    if p['unsupported'] is not None:
        if not isinstance(p['unsupported'],str) or p['unsupported'] not in catalog['unavailable']:raise MetricPlanError('未知的不支持原因。')
        return p
    if not {'metrics','dimensions'}<=set(p):raise MetricPlanError('计划必须明确metrics和dimensions。')
    available={m for v in catalog['views'].values() for m in v['metrics']}
    if scope is not None:
        _repair_plan_shape(p, scope)
        _align_projection(p, scope, available, catalog)
    if not isinstance(p['metrics'],list) or not 1<=len(p['metrics'])<=3 or any(not isinstance(m,str) for m in p['metrics']) or len(set(p['metrics']))!=len(p['metrics']):raise MetricPlanError('需要一到三个不重复的已定义指标。')
    if any(m not in available for m in p['metrics']):raise MetricPlanError('计划引用了未定义的指标。')
    if not isinstance(p['dimensions'],list) or len(p['dimensions'])>2 or any(not isinstance(d,str) or d not in {'state','month','category','payment_type'} for d in p['dimensions']) or len(set(p['dimensions']))!=len(p['dimensions']):raise MetricPlanError('未定义的分组维度组合。')
    if scope is not None and scope.get('grouping_override') is not None:p['dimensions']=list(scope['grouping_override'])
    if p['top'] is not None and (type(p['top']) is not int or not 1<=p['top']<=1000):raise MetricPlanError('排名数量必须是1到1000的整数。')
    if p['sort_by'] is not None and (not isinstance(p['sort_by'],str) or p['sort_by'] not in available|{'state','month','category','payment_type'}):raise MetricPlanError('未定义的排序ID。')
    if scope is not None and scope.get('metric_hints'):
        p['metrics']=list(scope['metric_hints'])
    elif scope is not None and scope.get('filters') and scope.get('metric_hint'):
        p['metrics']=[scope['metric_hint']]
    elif scope is not None and scope.get('metric_hint') and scope.get('grouping_override') and len(p['metrics']) == 1:
        p['metrics'] = [scope['metric_hint']]
    if scope is not None and scope.get('rank_limit') is None and not p['dimensions']:
        if len(p['metrics'])==1 and scope.get('metric_hint') is not None:p['metrics']=[scope['metric_hint']]
        # A scalar aggregate has no row ordering or top-N operation. Only the
        # verified current user scope can supply a ranking, never model noise.
        p['top']=None;p['sort_by']=None
    if scope is not None and scope.get('ordering'):
        p['sort_by'] = scope['ordering']['keys'][0]
        p['top'] = scope['rank_limit']
    if p['sort_by'] is not None and p['sort_by'] not in p['metrics'] and not (p['top'] is None and p['sort_by'] in p['dimensions']):raise MetricPlanError('排名必须按输出指标；非排名的分组维度只能升序。')
    if not p['dimensions'] and (p['top'] is not None or p['sort_by'] is not None):raise MetricPlanError('汇总指标不能添加未要求的排名。')
    if p['top'] is not None and p['sort_by'] is None:raise MetricPlanError('排名需要明确指标。')
    return p


def compile_plan(plan, scope, catalog):
    if catalog.get('kind')=='fact-v1':
        return _facts().compile_query(plan,scope,catalog)
    if plan['unsupported'] is not None:return {'success':False,'message':catalog['unavailable'][plan['unsupported']]['message']}
    plan=dict(plan)
    if scope.get('metric_hints') and plan['metrics']!=scope['metric_hints']:
        raise MetricPlanError('输出指标不完整或顺序与用户要求不一致。')
    if scope.get('grouping_override') is not None:plan['dimensions']=list(scope['grouping_override'])
    dimensions=plan['dimensions'];metrics=plan['metrics']
    ordering = scope.get('ordering')
    if ordering:
        keys = ordering['keys']
        allowed = [*dimensions, *metrics] if len(keys)==1 else dimensions
        if not dimensions or not 1<=len(keys)<=2 or any(key not in allowed for key in keys) or type(ordering['descending']) is not bool:
            raise MetricPlanError('排序字段必须是本次输出指标或分组列。')
        plan['sort_by'] = keys[0]
    if 'rank_limit' in scope:
        # The model cannot silently truncate a distribution or inherit an old
        # ranking. Only an explicit current user request supplies the row cap.
        plan['top']=scope['rank_limit']
        if plan['top'] is not None and plan['sort_by'] not in plan['metrics']:raise MetricPlanError('用户要求排名，必须选择本次输出指标进行排名。')
    filters=_checked_filters(scope.get('filters',[]),catalog)
    or_filters=_checked_or_filters(scope.get('or_filters',[]),filters,catalog)
    record_filter=any(f['field']=='payment_record_value' for f in filters+or_filters)
    count_records = 'payment_records' in metrics
    if count_records and (scope.get('payment_count_scope') != 'delivered'
                          or 'payment_records' not in (scope.get('metric_hints') or [scope.get('metric_hint')])):
        raise MetricPlanError('支付记录笔数需要明确的已送达范围与笔数请求。')
    if (record_filter or count_records) and not set(metrics) <= _RECORD_METRICS:
        raise MetricPlanError('单笔金额筛选或笔数仅支持支付记录金额和笔数，其他指标粒度未定义。')
    payment_filters=[f for f in filters if f['field']=='payment_type']
    order_count=any(m in ['orders','delivered_orders'] for m in metrics)
    exclusion_grain=scope.get('payment_exclusion_grain', 'orders' if order_count else 'records')
    exclude_payment_orders=bool(payment_filters and payment_filters[0]['op']=='ne' and exclusion_grain=='orders')
    category_filter=any(f['field']=='category' for f in filters)
    membership = scope.get('payment_membership', False)
    if membership and not (
            scope.get('whole_order_amount') and scope.get('payment_count_scope')=='delivered'
            and metrics == ['payments'] and not record_filter and not category_filter
            and set(dimensions) <= {'state','month'} and scope['date_basis']=='purchase'
            and len(payment_filters)==1 and payment_filters[0]['op']=='eq'):
        raise MetricPlanError('按支付方式选单仅支持已送达订单的整单支付总额。')
    per_order = any(f['field']=='order_record_count' for f in filters)
    if per_order and not (scope.get('per_order_selection') is True and len(payment_filters)==1
            and scope.get('payment_count_scope')=='delivered' and not or_filters
            and {'field':'order_status','op':'eq','value':'delivered'} in filters
            and (payment_filters[0]['op']=='eq' or exclude_payment_orders)
            and not category_filter and set(dimensions) <= {'state','month'}
            and len(metrics)==1 and metrics[0] in {'orders','delivered_orders','items'}
            and metrics[0]==scope.get('metric_hint') and scope['date_basis']=='purchase'):
        raise MetricPlanError('按每单支付笔数筛选需确认订单粒度、已送达范围和统计指标。')
    order_selection = membership or exclude_payment_orders or per_order
    # The order view also has an additive unit measure. Use that grain
    # for compatible mixed measures rather than joining order and item facts.
    item_rollup = ('items' in metrics and not category_filter and 'category' not in dimensions
                   and not (payment_filters or record_filter or 'payment_type' in dimensions)
                   and (any(f['field']=='order_payment_total' for f in filters+or_filters)
                        or any(key not in catalog['views']['items']['metrics'] for key in metrics)))
    if membership or per_order or (exclude_payment_orders and order_count) or item_rollup:
        view_key = 'orders'
    elif count_records or record_filter or 'payment_type' in dimensions or payment_filters:
        view_key = 'payments'
    elif category_filter or 'category' in dimensions or 'items' in metrics:
        view_key = 'items'
    else:
        view_key = 'orders'
    if scope.get('whole_order_amount') and (view_key!='orders' or 'payments' not in metrics):
        raise MetricPlanError('整单支付金额需在订单粒度汇总，请选择支付总额及订单粒度允许的分组。')
    view=catalog['views'][view_key]
    if (view_key=='payments' or payment_filters) and order_count and scope.get('payment_count_scope')!='delivered':
        raise MetricPlanError('支付方式订单计数目前仅包含已送达订单，请明确已送达状态。')
    if payment_filters and order_count and (len(metrics)>1 or 'payment_type' in dimensions):
        raise MetricPlanError('支付方式订单计数请单独查询，不能混合支付金额或按被排除的支付方式分组。')
    if any(m not in view['metrics'] for m in metrics) or any(d not in view['dimensions'] for d in dimensions):raise MetricPlanError('当前分组的可用指标ID为：'+', '.join(view['metrics'])+'。只能保持原问题所需指标，无法满足则unsupported=unknown；不能跨粒度连接明细来推测。')
    view_filters=[f for f in filters if not order_selection or f['field']!='payment_type']
    _checked_or_filters(or_filters,view_filters,catalog,view_key,metrics)
    if order_selection:_checked_filters(payment_filters,catalog,'payments')
    month='delivery_month' if scope['date_basis']=='delivery' else 'order_month'
    if view_key=='payments' and month=='delivery_month':raise MetricPlanError('当前支付方式指标只定义了下单时间归属。')
    confirmed = set(scope.get('metric_hints') or [scope.get('metric_hint')])
    if ('cancelled_orders' in metrics and
            (filters or or_filters or 'orders' not in metrics or scope['date_basis']!='purchase')):
        raise MetricPlanError('取消子集必须和全部状态下单总量一起查询。')
    if (set(metrics) & {'late_orders', 'cancelled_orders'}) - confirmed:
        raise MetricPlanError('条件计数需要明确的指标请求。')
    precision = scope.get('precision')
    if precision is not None and (type(precision) is not int or not 0 <= precision <= 6):
        raise MetricPlanError('输出精度必须为零到六的整数。')
    unrounded = {}
    selections=[];groups=[]
    for dimension in dimensions:
        column=view['dimensions'][dimension].replace('{month}',month)
        groups.append(exp.column(column));selections.append(exp.alias_(exp.column(column),dimension))
    for metric in metrics:
        expression=sqlglot.parse_one(view['metrics'][metric]['expression'],read='postgres')
        if precision is not None and metric in {'payments','gmv','aov','on_time_rate','cancel_rate','avg_items'}:
            unrounded[metric] = expression.copy()
            expression = exp.Round(this=exp.Cast(this=expression, to=exp.DataType.build('NUMERIC')),
                                   decimals=exp.Literal.number(precision))
        selections.append(exp.alias_(expression,metric))
    query=exp.select(*selections).from_(exp.Table(this=exp.to_identifier(view['table']),db=exp.to_identifier(catalog['schema'])))
    predicates=[]
    if scope['period']:
        start,end=scope['period'];time_column=month
        if len(start)==10:
            if view_key=='payments':raise MetricPlanError('支付方式视图未提供日级日期字段，当前仅支持下单月份范围。')
            time_column='order_delivered_customer_date' if scope['date_basis']=='delivery' else 'order_purchase_timestamp'
        predicates += [exp.GTE(this=exp.column(time_column),expression=exp.Literal.string(start)),exp.LT(this=exp.column(time_column),expression=exp.Literal.string(end))]
    if scope['state']:predicates.append(exp.EQ(this=exp.column('customer_state'),expression=exp.Literal.string(scope['state'])))
    operations={'eq':exp.EQ,'ne':exp.NEQ,'gt':exp.GT,'gte':exp.GTE,'lt':exp.LT,'lte':exp.LTE}
    cohort = scope.get('order_predicates', [])
    if cohort:
        if not isinstance(cohort,list):
            raise MetricPlanError('订单集合缺少明确的筛选条件。')
        _checked_or_filters([], cohort + [f for f in filters if f['field']=='order_status'], catalog, 'orders')
        if (view_key!='payments' or not record_filter or not count_records or or_filters or payment_filters
                or any(item['field']!='order_payment_total' for item in cohort)):
            raise MetricPlanError('跨表选单只支持已确认的整单金额筛选和单笔支付统计。')
        table = catalog['views']['orders']['table']
        subquery = exp.select(exp.Literal.number(1)).from_(exp.Table(
            this=exp.to_identifier(table),db=exp.to_identifier(catalog['schema'])).as_('matching_order'))
        subquery = subquery.where(exp.EQ(this=exp.column('order_id',table='matching_order'),
                                         expression=exp.column('order_id',table=view['table'])))
        for item in cohort:
            column = catalog['filter_fields'][item['field']]['column']
            subquery = subquery.where(operations[item['op']](this=exp.column(column, table='matching_order'),
                                                            expression=exp.Literal.number(item['value'])))
        predicates.append(exp.Exists(this=subquery))
    for item in filters:
        if order_selection and item['field']=='payment_type':
            # A semi-join selects each order once even if it has several
            # matching records. The anti-join also keeps orders without records.
            table=catalog['views']['payments']['table']
            alias='matching_payment' if item['op']=='eq' else 'excluded_payment'
            subquery=exp.select(exp.Literal.number(1)).from_(exp.Table(this=exp.to_identifier(table),db=exp.to_identifier(catalog['schema'])).as_(alias))
            subquery=subquery.where(exp.EQ(this=exp.column('order_id',table=alias),expression=exp.column('order_id',table=view['table'])),
                                   exp.EQ(this=exp.column('payment_type',table=alias),expression=exp.Literal.string(item['value'])))
            exists=exp.Exists(this=subquery)
            predicates.append(exists if item['op']=='eq' else exp.Not(this=exists))
            continue
        if item['field']=='order_status' and view_key!='orders':continue  # checked: implied delivered-only view
        rule=catalog['filter_fields'][item['field']]
        value=exp.Literal.number(item['value']) if rule['type']=='number' else exp.Literal.string(item['value'])
        predicate=operations[item['op']](this=exp.column(rule['column']),expression=value)
        if item['field']=='category' and item['op']=='ne':
            predicate=exp.Paren(this=exp.or_(predicate,exp.Is(this=exp.column(rule['column']),expression=exp.Null())))
        predicates.append(predicate)
    if or_filters:
        alternatives=[operations[item['op']](this=exp.column(catalog['filter_fields'][item['field']]['column']),expression=exp.Literal.number(item['value'])) for item in or_filters]
        predicates.append(exp.Paren(this=exp.or_(*alternatives)))
    if view_key=='orders' and all(view['metrics'][m]['scope']=='delivered' for m in metrics):predicates.append(exp.EQ(this=exp.column('delivered_flag'),expression=exp.Literal.number(1)))
    if len(metrics)==1 and view['metrics'][metrics[0]].get('nonnull'):
        predicates.append(exp.Not(this=exp.Is(this=exp.column(view['metrics'][metrics[0]]['nonnull']),expression=exp.Null())))
    if predicates:query=query.where(*predicates)
    if groups:query=query.group_by(*groups)
    if ordering:
        primary = [exp.Ordered(this=unrounded.get(key, exp.column(key)),desc=ordering['descending'],nulls_first=False) for key in keys]
        tiebreak = [exp.Ordered(this=exp.column(d),desc=False,nulls_first=False) for d in dimensions if d not in keys]
        query = query.order_by(*primary,*tiebreak)
    elif plan['sort_by'] in metrics:query=query.order_by(exp.Ordered(this=unrounded.get(plan['sort_by'], exp.column(plan['sort_by'])),desc=True),*[exp.Ordered(this=exp.column(d),desc=False,nulls_first=False) for d in dimensions])
    elif plan['sort_by'] in dimensions:query=query.order_by(exp.column(plan['sort_by']))
    elif 'month' in dimensions:query=query.order_by(*[exp.column(d) for d in dimensions])
    if dimensions:query=query.limit(plan['top'] or 1001)
    tables=[view['table']]
    if cohort:tables.append(catalog['views']['orders']['table'])
    if order_selection and view_key!='payments':tables.append(catalog['views']['payments']['table'])
    columns = [{'id': key, 'export_name': view['metrics'].get(key, {}).get('export_name', key)}
               for key in dimensions + metrics]
    return {'success':True,'sql':query.sql(dialect='postgres'),'tables':tables,'chart-type':'table',
            'brief':'经营指标查询','result_columns':columns}


def export_metric_result(answer, fields, rows):
    '''Expose units and grain without changing SQL aliases or result data.'''
    columns = answer.get('result_columns') or []
    if not columns or fields != [c['id'] for c in columns]:
        raise MetricPlanError('导出列与本次查询返回字段不一致。')
    names = [c['export_name'] for c in columns]
    if len(set(names)) != len(names) or any(not isinstance(row,(list,tuple)) or len(row)!=len(names) for row in rows):
        raise MetricPlanError('导出字段重复或存在不完整的数据行。')
    return {'columns':names,'rows':rows}


def metric_table(data, catalog):
    """Native table protocol from actual result metadata; never synthesizes rows."""
    fields=data.get('fields')
    if not isinstance(fields,list) or not fields or any(not isinstance(f,str) or not f for f in fields) or len(set(fields))!=len(fields):
        raise MetricPlanError('查询字段元数据无效，无法生成结果表格。')
    if catalog.get('kind')=='fact-v1':
        labels={**_metric_labels(catalog),**{k:d['label'] for k,d in catalog['dimensions'].items()}}
    else:
        labels={**_metric_labels(catalog),'state':'客户州','month':'月份','category':'商品品类','payment_type':'支付方式'}
    if any(f not in labels for f in fields):raise MetricPlanError('结果包含未定义的指标或维度列。')
    return {'type':'table','title':'经营指标查询结果','columns':[{'name':labels[f],'value':f} for f in fields]}


def ensure_complete_result(data):
    if len(data.get('data') or [])>1000:
        raise MetricPlanError('分组结果超过1000行，未返回不完整结果；请缩小日期范围或明确前N名。')
