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


def bound_profile(oid, dsid):
    bindings=json.loads(os.environ.get('SQLBOT_METRIC_BINDINGS','{}'))
    key=f'{oid}:{dsid}'
    if key not in bindings:return None
    path=Path(__file__).resolve().parents[2]/'business_profiles/olist.json'
    profile=json.loads(path.read_text(encoding='utf-8'))
    if profile['metric_catalog']['id']!=bindings[key]:raise MetricPlanError('业务指标绑定与已部署配置不一致。')
    return profile['metric_catalog']


def _calendar_period(text):
    """Resolve the documented calendar grammar without asking a model for dates."""
    if re.search(r'\d{1,2}月\s*\d{1,2}[日号]|\d{4}-\d{2}-\d{2}',text):
        raise MetricPlanError('当前指标层按自然月、季度、半年和年度定义；日级口径需先明确。')
    years=re.findall(r'((?:19|20)\d{2})\s*年',text)
    iso=list(re.finditer(r'(?<!\d)((?:19|20)\d{2})-(0[1-9]|1[0-2])(?![\d-])',text))
    if re.search(r'(?:19|20)\d{2}-\d{2}',text) and not iso:raise MetricPlanError('月份无效或日期格式不受支持。')
    if len(re.findall(r'第?[一二三四1-4]季度',text))>1 or ('上半年' in text and '下半年' in text):raise MetricPlanError('请明确一个季度或半年范围。')
    if len(set(years))>1 or len(iso)>1:raise MetricPlanError('请明确一个连续的时间范围。')
    if iso:
        _check_date_coverage(text, iso[0].start(), iso[0].end())
        year,month=map(int,iso[0].groups());length=1
    elif years:
        year=int(years[0]);quarter=re.search(r'第?([一二三四1-4])季度',text)
        month_match=re.search(r'\d{4}\s*年\s*(\d{1,2})月',text)
        if quarter:month=1+3*({'一':1,'二':2,'三':3,'四':4}.get(quarter[1],int(quarter[1]) if quarter[1].isdigit() else 0)-1);length=3
        elif '上半年' in text:month=1;length=6
        elif '下半年' in text:month=7;length=6
        elif month_match:month=int(month_match[1]);length=1
        elif '月' in text:raise MetricPlanError('无法确认月份范围，请使用明确的年月。')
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
    r'(?P<previous>上一个月|上个?月|往前一个月|前一个月)'
    r'|(?P<following>下一个月|下个?月|往后一个月|后一个月)'
)
_ALL_HISTORY = re.compile(r'全部历史|全历史|所有历史')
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


def _relative_period(question, period, previous):
    windows = list(_RECENT_MONTHS.finditer(question))
    shifts = list(_RELATIVE_MONTH.finditer(question))
    if len(windows) + len(shifts) > 1:
        raise MetricPlanError('存在多个相对月份，请明确一个统计范围。')
    if _ALL_HISTORY.search(question):
        if period is not None or windows or shifts:
            raise MetricPlanError('请明确使用全部历史或一个时间范围。')
        return None
    if not windows and not shifts:
        if period is None and _TIME_CHANGE.search(question):
            raise MetricPlanError('请明确新时间范围，例如完整年月。')
        return period
    anchor=period or previous
    if not anchor or len(anchor[0])!=7 or _month_shift(anchor[0],1)!=anchor[1]:
        raise MetricPlanError('无法确认相对月份，请明确一个基准或截止年月。')
    if windows:
        value=windows[0][1];numbers={'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}
        count=int(value) if value.isdigit() else numbers.get(value)
        if count is None or not 1<=count<=36:raise MetricPlanError('最近月份范围需为1到36个月。')
        return [_month_shift(anchor[0],1-count),anchor[1]]
    offset = -1 if shifts[0].lastgroup == 'previous' else 1
    return [_month_shift(anchor[0], offset), _month_shift(anchor[1], offset)]


_DATE_BASIS_TERMS = re.compile(
    r'(?P<payment>(?:支付|付款|实付|交易)(?:发生|成功|完成)?(?:日期|时间|月份|日))'
    r'|(?P<unavailable>(?:(?:预计|预估|预期|承诺)(?:实际)?(?:送达|收货|到货)'
    r'|发货|发运|出库|揽收|交运|签收|审批|审核|订单确认|取消)(?:日期|时间|月份|日))'
    r'|(?P<delivery>(?:实际)?(?:送达|收货|到货)(?:日期|时间|月份|日))'
    r'|(?P<purchase>(?:下单|订购)(?:日期|时间|月份|日))'
)


def _date_basis(question):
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
    if re.search(r'实际送达|按送达',question):
        return 'delivery'
    return 'purchase' if '下单' in question else None


_STATE_CODE = r'(?<![A-Za-z0-9_])[A-Za-z]{2}(?![A-Za-z0-9_])'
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
    explicit = re.findall(r'(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]*)\s*州', text)
    if any(value.upper() not in allowed and not re.fullmatch(r'top\d+', value, re.I) for value in explicit):
        raise MetricPlanError('州代码无效，请使用已定义的客户州。')
    if any(_assigned_state(match, allowed) is None for match in _STATE_ASSIGNMENT.finditer(text)):
        raise MetricPlanError('州代码或比较方式无效，请使用已定义的客户州代码，并明确包含或排除。')
    values=list(dict.fromkeys(v.upper() for v in re.findall(_STATE_CODE,text)))
    known=[v for v in values if v in allowed]
    if len(known)>1:raise MetricPlanError('当前单次查询需要明确一个客户州，或查询全部州。')
    return known[0] if known else None


def _rank_limit(text):
    text=re.sub(r'前[一二两三四五六七八九十\d]+(?:个?月|天|年|问|次问|次回答)', '',text)
    if re.search(r'最低|倒数',text):raise MetricPlanError('请将最低或倒数排名写成按明确指标升序取前N名。')
    values=re.findall(r'(?:前|最高的?|(?<![a-z])top)\s*(-?\d+|[一二两三四五六七八九十]+)(?![\d一二两三四五六七八九十百千万])',text,re.I)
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
                    '到货月份':'month','实际到货月份':'month',
                    '商品品类':'category','品类':'category','支付方式':'payment_type','付款方式':'payment_type'}
_DIMENSIONS = set(_DIMENSION_NAMES.values())


def _grouping_override(question, catalog):
    positive={};negative=set()
    for dimension,phrases in catalog.get('grouping_phrases',{}).items():
        for phrase in phrases:
            for match in re.finditer(re.escape(phrase),question):
                prefix=question[max(0,match.start()-5):match.start()].rstrip()
                if re.search(r'(?:不(?:要|需要|需|再)?|无需|取消)$',prefix):negative.add(dimension)
                elif not re.match(r'\s*(?:筛选|过滤|限定)',question[match.end():]):positive[dimension]=min(positive.get(dimension,match.start()),match.start())
    term='|'.join(sorted(_DIMENSION_NAMES,key=len,reverse=True))
    for clause in re.finditer(r'按([^，。；？?]+)',question):
        tail=clause[1];offset=0;entries=[]
        while True:
            match=re.match(r'\s*('+term+')',tail[offset:])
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
    labels={}
    for view in catalog['views'].values():
        for key,value in view['metrics'].items():labels.setdefault(key,value['label'])
    return labels


def _literal_metric(question, catalog):
    # Conservative linking to the existing canonical measure names. Multiple
    # requested outputs and negated names remain outside this scalar shortcut.
    if re.search(r'和|与|及|分别|依次|同时|、',question):return None
    found=set()
    for metric,label in _metric_labels(catalog).items():
        name=re.split(r'[（(，,]',label,maxsplit=1)[0]
        for match in re.finditer(re.escape(name),question):
            prefix=question[max(0,match.start()-5):match.start()].rstrip()
            if not re.search(r'(?:不(?:要|需要|需|查)?|无需)$',prefix):found.add(metric)
    return next(iter(found)) if len(found)==1 else None


_ORDER_AMOUNT_NAMES = r'订单支付总额|订单总支付额|订单实付金额|每单支付金额|每单实付金额'
_ORDER_AMOUNT = rf'(?:{_ORDER_AMOUNT_NAMES}|支付总额|总支付额)'
_RECORD_AMOUNT = r'(?:单笔支付记录金额|单笔支付金额|每笔支付金额|支付记录的金额|支付记录金额)'
_ORDER_REFERENCE = r'(?:这些|上述|这批|该批|刚才的|上一问的|该)(?:已送达)?订单'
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
    '银行票据': 'boleto', 'boleto': 'boleto',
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
_UNKNOWN_PAYMENT = '未知或未定义的支付方式，请使用信用卡、借记卡、boleto或voucher等已定义值。'
_CLEAR_FIELDS = {
    'state': r'(?:客户)?州(?:代码)?|(?:客户)?地区',
    'order_status': r'(?:订单)?状态',
    'payment_type': _PAYMENT_FIELD,
    'category': r'(?:商品)?品类',
    'order_payment_total': _ORDER_AMOUNT + r'|(?:订单)?金额',
    'payment_record_value': _RECORD_AMOUNT,
}
_CLEAR_MARKER = re.compile(r'不限定|不限制|不限')
_CLEAR_FILTER = re.compile(
    r'(?:' + _CLEAR_MARKER.pattern + r')\s*(?:'
    + '|'.join(f'(?P<{field}>{pattern})' for field, pattern in _CLEAR_FIELDS.items())
    + r')(?:\s*(?:筛选|条件|限制))?'
)
_CLEAR_LIST = re.compile(r'\s*(?:以及|和|与|及|、)\s*(?:' + '|'.join(_CLEAR_FIELDS.values()) + r')')


def _cleared_fields(question):
    return {match.lastgroup for match in _CLEAR_FILTER.finditer(question)}


def _payment_value(match):
    value = _PAYMENT_ALIASES.get(match['value'].casefold())
    if value is None:
        raise MetricPlanError(_UNKNOWN_PAYMENT)
    if match['code'] and match['code'].casefold() != value:
        raise MetricPlanError('支付方式的名称与代码冲突，请明确一个值。')
    return value


def _condition_parts(question, catalog):
    """Parse the supported predicate grammar independently of output measures.

    Values become typed filter IDs, never SQL. Recognized spans are removed
    before output linking; residual comparisons fail closed rather than vanish.
    """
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
    filters=[];spans=[];or_filters=[]
    payment_exclusion_grains = set()
    def add(field,op,value,start,end):
        item={'field':field,'op':op,'value':value}
        if item not in filters:filters.append(item)
        spans.append((start,end))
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
            if left and re.search(r'(?:不|未|没|并非|不是)(?:再)?(?:使用|采用|通过|用|排除|包含|包括)?\s*$',before[:left.start()]):
                raise MetricPlanError(subject+'存在多重否定，请明确包含还是排除。')
            unresolved=r'(?:不|未|没|非|!=|<>|\bnot\b)[^\d，,。；;？?]{0,12}$' if payment or category else r'(?:不|未|没|非).{0,8}(?:属于|来自|位于|排除|包含|包括)\s*$'
            if not left and re.search(unresolved,prefix,re.I):
                raise MetricPlanError(subject+'的否定条件未被完整识别，请明确包含或排除。')
        return bool(left or right),left.start() if left else start,end+right.end() if right else end

    def add_payment(value, start, end, comparison_excludes=False):
        predicate_start = start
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
               '不超过':'lte','不高于':'lte','小于等于':'lte','至多':'lte','<=':'lte',
               '不等于':'ne','!=':'ne','<>':'ne','超过':'gt','高于':'gt','大于':'gt','>':'gt',
               '低于':'lt','少于':'lt','小于':'lt','<':'lt','等于':'eq','=':'eq'}
    op_pattern='|'.join(re.escape(v) for v in sorted(operators,key=len,reverse=True))
    amount_label='(?:'+_RECORD_AMOUNT+'|'+_ORDER_AMOUNT+')'
    numeric=(r'(?P<operator>'+op_pattern+r')\s*(?P<number>-?\d+(?:\.\d+)?)(?:\s*(?P<currency>BRL|USD|CNY|美元|人民币|元))?'
             r'(?![0-9A-Za-z_.%％]|,\d|\s*(?:[十百千万亿兆€£¥￥$]|(?:欧|日|港|澳|加|韩|新加坡)元|英镑))')
    first=re.compile(r'(?P<label>'+amount_label+r')\s*'+numeric,re.I)
    following=re.compile(r'\s*(?:或者|或|\bOR\b|\|\|)\s*(?:(?P<label>'+amount_label+r')\s*)?'+numeric,re.I)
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
        else:add(field,conditions[0]['op'],conditions[0]['value'],start,end)
        consumed=end
    remaining=list(question)
    for start,end in spans:remaining[start:end]=' '*(end-start)
    remaining=''.join(remaining)
    if (re.search(r'(?:商品)?品类\s*(?:不等于|不是|不为|!=|<>|等于|为|是|=|为空|缺失|未分类)',remaining)
            or re.search(r'[A-Za-z][A-Za-z0-9_]*\s*(?:商品)?品类',remaining)):
        raise MetricPlanError('品类筛选未被完整识别或值未定义，请明确一个原始品类代码及包含或排除关系。')
    if re.search(r'或者|或|\bOR\b|\|\|',remaining,re.I):raise MetricPlanError('OR组合未被完整识别；目前仅支持同一金额字段的相邻比较，请明确字段、数字与分组。')
    if re.search(amount_label+r'\s*(?:'+op_pattern+r')',remaining,re.I):raise MetricPlanError('金额阈值需使用合法数字，当前表达未被完整识别。')
    if re.search(r'(?:'+op_pattern+r')\s*(?:-?\d|[一二两三四五六七八九十百千万])',remaining,re.I):
        # A built-in count of >=2 payment records is an existing metric, not
        # a monetary predicate. Other uncovered comparisons must not be lost.
        remaining_check=re.sub(r'(?:不少于|至少)(?:两|2)笔','',remaining) if re.search(r'订单(?:数|量)|多少(?:单|笔)|订单有多少',remaining) and '支付' in remaining else remaining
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
        if 'payment_record_value' in amount_fields and '已送达' not in question:raise MetricPlanError('单笔支付阈值仅支持已送达支付记录粒度，请明确已送达。')
        if '已送达' not in question:raise MetricPlanError('订单支付总额仅对已送达订单定义，请明确已送达状态。')
        filters.append({'field':'order_status','op':'eq','value':'delivered'})
    if (any(f['field']=='payment_type' for f in filters) and '已送达' in remaining
            and 'order_status' not in cleared and not re.search(r'全部状态|所有状态',question)):
        item={'field':'order_status','op':'eq','value':'delivered'}
        if item not in filters:filters.append(item)
    remaining=_CLEAR_FILTER.sub(' ', remaining)
    return filters,remaining,or_filters,next(iter(payment_exclusion_grains), None)


def _output_mentions(text,question,filters,catalog):
    candidates=[(match.start(),match.end(),'payments') for match in _WHOLE_ORDER_AMOUNT.finditer(text)
                if not match['unspecified']]
    count_metric='orders' if any(f['field']=='order_status' for f in filters) or '已送达' not in question else 'delivered_orders'
    names={re.split(r'[（(，,]',label,maxsplit=1)[0]:metric for metric,label in _metric_labels(catalog).items()}
    names.update({'订单数':count_metric,'订单数量':count_metric,'订单量':count_metric,'商品成交额':'gmv','GMV':'gmv',
                  '已送达订单数':'delivered_orders','已送达订单量':'delivered_orders',
                  '全部状态订单量':'orders','全部状态订单数':'orders','所有状态订单量':'orders','所有状态订单数':'orders',
                  '全部订单量':'orders','全部订单数':'orders'})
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


_ORDER_DIRECTION = re.compile(
    r'(?P<asc>升序|(?:从|由)(?:低[到至]高|小[到至]大|少[到至]多|早[到至]晚))'
    r'|(?P<desc>降序|(?:从|由)(?:高[到至]低|大[到至]小|多[到至]少|晚[到至]早))'
)


def _explicit_order(question, remaining, filters, catalog):
    directions = list(_ORDER_DIRECTION.finditer(remaining))
    if not directions:
        return None, remaining, [], []
    if len(directions) != 1:
        raise MetricPlanError('请明确一个排序方向。当前支持单指标排序或同方向的分组列排序。')
    cue = directions[0]
    descending = cue.lastgroup == 'desc'
    if not descending and re.search(r'最高', remaining):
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
    aliases = {'商品额':'gmv','成交额':'gmv','件数':'items','支付金额':'payments'}
    separator = r'以及|[、，,和与及]'

    def field_id(name):
        if name in _DIMENSION_NAMES:
            return _DIMENSION_NAMES[name]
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

    keys = [field_id(part.strip()) for part in re.split(separator, subject)]
    if None in keys or len(keys)>2 or len(set(keys))!=len(keys) or (len(keys)>1 and not set(keys)<=_DIMENSIONS):
        raise MetricPlanError('排序字段不明确。请指定一个已定义的指标或当前分组列。')
    if any(metric != keys[0] and re.match(r'\s*(?:排名\s*)?(?:最高|前\s*[\d一二两三四五六七八九十])', remaining[end:])
           for _,end,metric in _output_mentions(remaining, question, filters, catalog)):
        raise MetricPlanError('入榜指标与排序字段冲突。请确认本次排名采用的指标。')
    mask_start = 0
    if marker:
        mask_start = marker.start() if marker[0] in {'按','按照','以'} else marker.end()
    suffix = re.match(r'\s*(?:排序|排列)', remaining[cue.end():])
    end = cue.end() + (suffix.end() if suffix else 0)
    group_text = remaining[:cue.start()-len(clause)+mask_start] + ' ' + remaining[end:]
    dims, metrics = [], []
    if '返回' in group_text:
        projection = re.split(r'[。；;！？?]', group_text.rsplit('返回',1)[-1],1)[0]
        columns = [field_id(part.strip()) for part in re.split(separator,projection) if part.strip()]
        dims = [col for col in columns if col in _DIMENSIONS]
        metrics = [col for col in columns if col not in _DIMENSIONS]
        if None in columns or len(set(columns))!=len(columns) or columns!=dims+metrics or len(dims)>2 or not 1<=len(metrics)<=3:
            raise MetricPlanError('返回列表含未识别、重复或未定义的列顺序。请先写分组列，再写一到三个已定义指标。')
    return {'keys':keys,'descending':descending}, group_text, dims, metrics


_ADDED_FILTERS = r'再加|追加|增加|新增|加上|叠加|添加'
_REUSE_FILTERS = rf'沿用|不变|其他条件|筛选条件|其中|{_ORDER_REFERENCE}|同一筛选|改查|改为|改成|换成|{_ADDED_FILTERS}'
_FOLLOWUP_OUTPUT = r'(?:(?:已送达)?订单(?:数(?:量)?|量)|有多少(?:单|订单)|支付(?:记录)?(?:的)?金额(?:合计)?|支付总额)'
_SHORT_PAYMENT_FOLLOWUP = re.compile(rf'\s*(?:那(?:么)?[，,\s]*{_FOLLOWUP_OUTPUT}呢?|{_FOLLOWUP_OUTPUT}呢)\s*[。？?！!]?\s*')
_ALL_STATES = re.compile(r'(?:各(?:个)?|所有|全部)(?:巴西)?(?:客户)?州')


def _unlimited_state(question):
    return 'state' in _cleared_fields(question) or _ALL_STATES.search(question) is not None


def _inherits_filters(question, specified_period):
    return bool(re.search(_REUSE_FILTERS, question) or _TIME_CHANGE.search(question) or _CLEAR_FILTER.search(question)
                or (specified_period is None and (_RELATIVE_MONTH.search(question) or _RECENT_MONTHS.search(question)
                                                  or _SHORT_PAYMENT_FOLLOWUP.fullmatch(question))))


def _filtered_output(question, remaining, filters, catalog):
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
    for part in re.split(r'(和|与|以及|及|、)',projection):
        if re.fullmatch(r'和|与|以及|及|、',part):offset+=len(part);continue
        end=offset+len(part)
        if not any(offset<=a<end for a,b,m in mentions) and re.search(r'[\u4e00-\u9fffA-Za-z]',part):
            raise MetricPlanError('输出列表含未识别指标，请明确每一个输出名称，不能只返回其中部分。')
        offset=end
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
        includes_delivered=(op=='eq' and value=='delivered') or (op=='ne' and value!='delivered')
        implicit_delivered=field=='order_status' and includes_delivered and view_key in ['items','payments']
        if view_key and view_key not in rule['views'] and not implicit_delivered:raise MetricPlanError('该筛选与当前指标粒度不兼容，请使用订单粒度或支付记录金额。')
        if field=='order_status' and not includes_delivered and metrics:
            if any(catalog['views'][view_key]['metrics'][m]['scope']=='delivered' for m in metrics):raise MetricPlanError('该金额或履约指标只对已送达订单定义，不能与当前非送达状态条件组合。')
        if field=='order_status' and metrics and 'cancel_rate' in metrics:
            raise MetricPlanError('订单取消率的分母包含所选范围的全部订单状态，请取消状态筛选后查询，不能先筛选分母。')
    if any(f['field']=='order_payment_total' for f in filters) and {'field':'order_status','op':'eq','value':'delivered'} not in filters:
        raise MetricPlanError('订单支付总额阈值只定义在已送达订单范围，不能取消或改为其他订单状态。')
    if any(f['field']=='payment_record_value' for f in filters) and {'field':'order_status','op':'eq','value':'delivered'} not in filters:
        raise MetricPlanError('单笔支付阈值仅支持已送达支付记录粒度，不能取消已送达范围。')
    if {'order_payment_total','payment_record_value'}<={f['field'] for f in filters}:raise MetricPlanError('订单与单笔金额筛选跨粒度，当前请拆分。')
    return filters


def _checked_or_filters(or_filters,filters,catalog,view_key=None,metrics=None):
    if not isinstance(or_filters,list) or len(or_filters)>4 or len(or_filters)==1:raise MetricPlanError('OR条件需为2到4项同字段比较。')
    _checked_filters(filters+or_filters,catalog,view_key,metrics)
    if or_filters and (len({f['field'] for f in or_filters})!=1 or or_filters[0]['field'] not in ['order_payment_total','payment_record_value']):
        raise MetricPlanError('OR仅支持同一已定义金额字段。')
    return or_filters


def _merge_filter_parts(question,previous_filters,previous_or,filters,or_filters,state,previous_state):
    added = {item['field'] for item in filters + or_filters}
    if state:
        added.add('state')
    cleared = _cleared_fields(question)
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
        if state and (previous_state and state!=previous_state or any(f['field']=='state' for f in previous_filters)):
            raise MetricPlanError('追加地区与已有地区条件不一致，请明确替换地区或保留原地区。')
        replaced-=added
    merged=[f for f in previous_filters if f['field'] not in replaced]
    for item in filters:
        if item not in merged:merged.append(item)
    return merged,or_filters or [f for f in previous_or if f['field'] not in replaced]


def _requested_whole_order_amounts(text):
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
        if outputs == ['payments']:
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


def resolve_scope(question, history, catalog):
    previous_period=None;previous_state=None;previous_basis='purchase';previous_filters=[];previous_or=[];previous_error=False
    previous_period_unconfirmed = False
    previous_all_history = False
    previous_state_unconfirmed = False
    previous_payment_exclusion_grain = None
    for old in history:
        try:
            historical_basis = _date_basis(old)
        except MetricPlanError:
            historical_basis = None
            previous_basis = None
        specified_period = None
        try:
            specified_period = _period(old)
            old_period = _relative_period(old, specified_period, previous_period)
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
            old_filters,old_remaining,old_or,old_payment_grain=_condition_parts(old,catalog)
            reusing=_inherits_filters(old,specified_period)
            if reusing:
                if not previous_error:
                    previous_filters,previous_or=_merge_filter_parts(old,previous_filters,previous_or,old_filters,old_or,old_state,previous_state)
            else:previous_filters,previous_or=old_filters,old_or
            previous_error=previous_error and reusing
            if not _has_negative_payment_filter(previous_filters):
                previous_payment_exclusion_grain = None
            elif not previous_error and any(item['field']=='payment_type' for item in old_filters):
                # Metric-only follow-ups never reinterpret the last explicit exclusion.
                previous_payment_exclusion_grain = _negative_payment_grain(old, old_remaining, previous_filters,
                                                                          previous_or, catalog, old_payment_grain)
        except MetricPlanError:
            previous_filters=[];previous_or=[];previous_error=True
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
    specified_period = _period(question)
    period = _relative_period(question, specified_period, previous_period)
    all_history = bool(_ALL_HISTORY.search(question))
    if period is None and not all_history:
        if previous_period_unconfirmed:
            raise MetricPlanError('上一问的时间范围尚未确认，请给出明确的时间起止或指定全部历史。')
        period = previous_period
    state=_state(question,catalog['states'])
    filters,remaining,or_filters,payment_exclusion_grain=_condition_parts(question,catalog)
    specifies_payment = any(item['field']=='payment_type' for item in filters)
    cleared = _cleared_fields(question)
    unlimited_state = _unlimited_state(question)
    if previous_state_unconfirmed and state is None and not unlimited_state:
        raise MetricPlanError('上一问的地区筛选尚未确认，请明确有效客户州或不限定客户州。')
    if _inherits_filters(question,specified_period):
        if previous_error:raise MetricPlanError('上一问的筛选条件未被确认，请重新明确完整筛选。')
        filters,or_filters=_merge_filter_parts(question,previous_filters,previous_or,filters,or_filters,state,previous_state)
    excluded=any(f['field']=='state' for f in filters)
    if excluded:state=None
    elif state is None and not unlimited_state:state=previous_state
    basis = _date_basis(question) or previous_basis
    if basis is None:
        raise MetricPlanError('上一问的日期口径尚未确认。请明确按下单时间或实际送达日期。')
    if period is None and not (all_history or previous_all_history) and (
        re.search(r'沿用|不变|刚才|上面|仍用',question) or _SHORT_PAYMENT_FOLLOWUP.fullmatch(question)
    ):
        raise MetricPlanError('没有已确认的历史时间范围，请补充年月。')
    rank_limit = _rank_limit(question)
    ordering, group_text, projected_dims, projected_metrics = _explicit_order(question, remaining, filters, catalog)
    grouping=_grouping_override(group_text if ordering else question,catalog)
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
    category_filter=any(f['field']=='category' for f in filters)
    if grouping is None and rank_limit is None and not ordering and (category_filter or state and period and _DATE_BASIS_TERMS.search(question)):
        # Fixed category or date/state predicates do not request extra output
        # columns in a scalar answer.
        without_basis = re.sub(r'(?:按(?:照)?|以)\s*(?:'+_DATE_BASIS_TERMS.pattern+r')', ' ', question)
        mentions = {m for _,_,m in _output_mentions(remaining,question,filters+or_filters,catalog)}
        if len(mentions)==1 and not re.search(r'按|各|每|逐|分组|分布|分别|明细|排名|前|最高|最低',without_basis):
            grouping = []
    payment_filter=any(f['field']=='payment_type' for f in filters)
    record_filter=any(f['field']=='payment_record_value' for f in filters+or_filters)
    payment_group=grouping is not None and 'payment_type' in grouping
    payment_context=payment_filter or payment_group
    whole_order_amounts=_requested_whole_order_amounts(remaining)
    if whole_order_amounts and (payment_context or record_filter):
        if payment_filter and not (record_filter or payment_group):
            raise MetricPlanError('按支付方式筛选后的整单金额尚未定义。请查询该方式的支付记录金额，或不限定支付方式后查询整单金额。')
        raise MetricPlanError('按支付记录筛选或分组后的整单金额尚未定义。请查询匹配的支付记录金额，'
                              '或移除当前生效的单笔金额筛选、支付方式筛选及支付方式分组后查询整单金额。')
    if (payment_context or record_filter) and (basis=='delivery' or period and len(period[0])==10):
        raise MetricPlanError('支付方式视图仅定义下单月份，未提供日级或送达日期字段；请改用下单月份范围。')
    measure_question = _CLEAR_FILTER.sub(' ', question) if cleared else question
    result={'period':period,'state':state,'date_basis':basis,'rank_limit':rank_limit,
            'grouping_override':grouping,'metric_hint':_literal_metric(measure_question,catalog)}
    if any(not match['unspecified'] for match in whole_order_amounts):result['whole_order_amount']=True
    if ordering:result['ordering']=ordering
    if filters:
        _checked_or_filters(or_filters,filters,catalog)
        result['filters']=filters
        if or_filters:result['or_filters']=or_filters
        outputs=projected_metrics or _filtered_output(question,remaining,filters+or_filters,catalog)
        result['metric_hint']=outputs[0] if len(outputs)==1 else None
        if len(outputs)>1:result['metric_hints']=outputs
        if category_filter and any(m not in ['gmv','items'] for m in outputs):
            raise MetricPlanError('商品品类筛选仅支持商品成交额和已售商品件数，订单数及支付指标涉及不同粒度，请拆分查询。')
        if payment_filter and any(m not in ['payments','orders','delivered_orders'] for m in outputs):raise MetricPlanError('支付方式筛选仅支持支付记录金额或去重订单数，未定义相应客单价或商品成交额。')
        if payment_filter and len(outputs)>1 and any(m in ['orders','delivered_orders'] for m in outputs):
            raise MetricPlanError('支付方式订单计数请单独查询；同时查询金额需先明确支付记录金额还是这些订单的全部支付额。')
        if record_filter and outputs!=['payments']:raise MetricPlanError('单笔金额筛选当前只汇总匹配支付记录金额，订单计数或订单总额涉及不同粒度，请拆分。')
    elif not projected_metrics:
        mentions={m for _,_,m in _output_mentions(remaining,question,[],catalog)}
        if len(mentions)>3:raise MetricPlanError('当前一次最多返回三个指标，请拆分输出列表，不能省略其中的指标。')
        masked_metric = cleared and _literal_metric(question, catalog) != result['metric_hint']
        if len(mentions)==3 or {'orders','delivered_orders'}<=mentions or 'order_status' in cleared or masked_metric:
            result['metric_hints']=_filtered_output(question,remaining,[],catalog)
            result['metric_hint']=None
    if projected_metrics:
        result['metric_hints'] = projected_metrics
        result['metric_hint'] = projected_metrics[0] if len(projected_metrics)==1 else None
    if payment_context:
        result['payment_count_scope']='delivered' if '已送达' in question or {'field':'order_status','op':'eq','value':'delivered'} in filters else None
        if 'order_status' in cleared or re.search(r'全部状态|所有状态',question):result['payment_count_scope']=None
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


def policy_refusal(question, catalog):
    text=question.casefold()
    if re.search(r'同比|环比|增长率',question):return '当前未定义同比、环比或增长率口径，请明确两个比较期间与计算规则。'
    if re.search(r'每州|每个州|各州内|组内',question) and re.search(r'前[一二三四五六七八九十\d]|排名',question):return '当前支持全局排名，组内排名尚未定义，请明确全局Top N或分组内规则。'
    for key in ['write','refund','profit','inventory','fx']:
        policy=catalog['unavailable'][key]
        if any(word.casefold() in text for word in policy['words']):return policy['message']
    live=catalog['unavailable']['live']
    if any(w in question for w in live['words']) and ('实时' in question or _period(question) is None):return live['message']
    return None


def planner_task(question, history, catalog, scope=None):
    metrics=_metric_labels(catalog)
    compiler_fields={'metric_hint','whole_order_amount','payment_exclusion_grain'}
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
    return task


def parse_plan(raw, catalog, scope=None):
    raw=raw.strip()
    if raw.startswith('```'):raw=re.sub(r'^```(?:json)?\s*','',raw).removesuffix('```').strip()
    try:p=json.loads(raw)
    except (ValueError,TypeError) as error:raise MetricPlanError('指标计划不是合法JSON。') from error
    keys={'metrics','dimensions','top','sort_by','unsupported'}
    if not isinstance(p,dict) or set(p)-keys:raise MetricPlanError('指标计划包含未授权的SQL/字段。')
    for optional in ['top','sort_by','unsupported']:p.setdefault(optional,None)
    if p['unsupported'] is not None:
        if not isinstance(p['unsupported'],str) or p['unsupported'] not in catalog['unavailable']:raise MetricPlanError('未知的不支持原因。')
        return p
    if not {'metrics','dimensions'}<=set(p):raise MetricPlanError('计划必须明确metrics和dimensions。')
    if not isinstance(p['metrics'],list) or not 1<=len(p['metrics'])<=3 or any(not isinstance(m,str) for m in p['metrics']) or len(set(p['metrics']))!=len(p['metrics']):raise MetricPlanError('需要一到三个不重复的已定义指标。')
    available={m for v in catalog['views'].values() for m in v['metrics']}
    if any(m not in available for m in p['metrics']):raise MetricPlanError('计划引用了未定义的指标。')
    if not isinstance(p['dimensions'],list) or len(p['dimensions'])>2 or any(not isinstance(d,str) or d not in {'state','month','category','payment_type'} for d in p['dimensions']) or len(set(p['dimensions']))!=len(p['dimensions']):raise MetricPlanError('未定义的分组维度组合。')
    if scope is not None and scope.get('grouping_override') is not None:p['dimensions']=list(scope['grouping_override'])
    if p['top'] is not None and (type(p['top']) is not int or not 1<=p['top']<=1000):raise MetricPlanError('排名数量必须是1到1000的整数。')
    if p['sort_by'] is not None and (not isinstance(p['sort_by'],str) or p['sort_by'] not in available|{'state','month','category','payment_type'}):raise MetricPlanError('未定义的排序ID。')
    if scope is not None and scope.get('metric_hints'):
        p['metrics']=list(scope['metric_hints'])
    elif scope is not None and scope.get('filters') and scope.get('metric_hint'):
        p['metrics']=[scope['metric_hint']]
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
    if record_filter and metrics!=['payments']:raise MetricPlanError('单笔金额筛选仅支持支付记录金额，其他指标粒度未定义。')
    payment_filters=[f for f in filters if f['field']=='payment_type']
    order_count=any(m in ['orders','delivered_orders'] for m in metrics)
    exclusion_grain=scope.get('payment_exclusion_grain', 'orders' if order_count else 'records')
    exclude_payment_orders=bool(payment_filters and payment_filters[0]['op']=='ne' and exclusion_grain=='orders')
    category_filter=any(f['field']=='category' for f in filters)
    view_key='orders' if exclude_payment_orders and order_count else 'payments' if record_filter or 'payment_type' in dimensions or payment_filters else 'items' if category_filter or 'category' in dimensions or 'items' in metrics else 'orders'
    if scope.get('whole_order_amount') and (view_key!='orders' or 'payments' not in metrics):
        raise MetricPlanError('整单支付金额需在订单粒度汇总，请选择支付总额及订单粒度允许的分组。')
    view=catalog['views'][view_key]
    if (view_key=='payments' or payment_filters) and order_count and scope.get('payment_count_scope')!='delivered':
        raise MetricPlanError('支付方式订单计数目前仅包含已送达订单，请明确已送达状态。')
    if payment_filters and order_count and (len(metrics)>1 or 'payment_type' in dimensions):
        raise MetricPlanError('支付方式订单计数请单独查询，不能混合支付金额或按被排除的支付方式分组。')
    if any(m not in view['metrics'] for m in metrics) or any(d not in view['dimensions'] for d in dimensions):raise MetricPlanError('当前分组的可用指标ID为：'+', '.join(view['metrics'])+'。只能保持原问题所需指标，无法满足则unsupported=unknown；不能跨粒度连接明细来推测。')
    view_filters=[f for f in filters if not exclude_payment_orders or f['field']!='payment_type']
    _checked_or_filters(or_filters,view_filters,catalog,view_key,metrics)
    if exclude_payment_orders:_checked_filters(payment_filters,catalog,'payments')
    month='delivery_month' if scope['date_basis']=='delivery' else 'order_month'
    if view_key=='payments' and month=='delivery_month':raise MetricPlanError('当前支付方式指标只定义了下单时间归属。')
    selections=[];groups=[]
    for dimension in dimensions:
        column=view['dimensions'][dimension].replace('{month}',month)
        groups.append(exp.column(column));selections.append(exp.alias_(exp.column(column),dimension))
    for metric in metrics:
        expression=sqlglot.parse_one(view['metrics'][metric]['expression'],read='postgres')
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
    for item in filters:
        if exclude_payment_orders and item['field']=='payment_type':
            # Order-level negation means no such record exists, not merely
            # that some other method exists. Keep orders with missing records.
            table=catalog['views']['payments']['table'];alias='excluded_payment'
            subquery=exp.select(exp.Literal.number(1)).from_(exp.Table(this=exp.to_identifier(table),db=exp.to_identifier(catalog['schema'])).as_(alias))
            subquery=subquery.where(exp.EQ(this=exp.column('order_id',table=alias),expression=exp.column('order_id',table=view['table'])),
                                   exp.EQ(this=exp.column('payment_type',table=alias),expression=exp.Literal.string(item['value'])))
            predicates.append(exp.Not(this=exp.Exists(this=subquery)));continue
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
        primary = [exp.Ordered(this=exp.column(key),desc=ordering['descending'],nulls_first=False) for key in keys]
        tiebreak = [exp.Ordered(this=exp.column(d),desc=False,nulls_first=False) for d in dimensions if d not in keys]
        query = query.order_by(*primary,*tiebreak)
    elif plan['sort_by'] in metrics:query=query.order_by(exp.Ordered(this=exp.column(plan['sort_by']),desc=True),*[exp.Ordered(this=exp.column(d),desc=False,nulls_first=False) for d in dimensions])
    elif plan['sort_by'] in dimensions:query=query.order_by(exp.column(plan['sort_by']))
    elif 'month' in dimensions:query=query.order_by(*[exp.column(d) for d in dimensions])
    if dimensions:query=query.limit(plan['top'] or 1001)
    tables=[view['table']]
    if exclude_payment_orders and view_key!='payments':tables.append(catalog['views']['payments']['table'])
    return {'success':True,'sql':query.sql(dialect='postgres'),'tables':tables,'chart-type':'table','brief':'经营指标查询'}


def metric_table(data, catalog):
    """Native table protocol from actual result metadata; never synthesizes rows."""
    fields=data.get('fields')
    if not isinstance(fields,list) or not fields or any(not isinstance(f,str) or not f for f in fields) or len(set(fields))!=len(fields):
        raise MetricPlanError('查询字段元数据无效，无法生成结果表格。')
    labels={**_metric_labels(catalog),'state':'客户州','month':'月份','category':'商品品类','payment_type':'支付方式'}
    if any(f not in labels for f in fields):raise MetricPlanError('结果包含未定义的指标或维度列。')
    return {'type':'table','title':'经营指标查询结果','columns':[{'name':labels[f],'value':f} for f in fields]}


def ensure_complete_result(data):
    if len(data.get('data') or [])>1000:
        raise MetricPlanError('分组结果超过1000行，未返回不完整结果；请缩小日期范围或明确前N名。')
