"""Conservative Chinese rewrites before the existing typed filter parser.

Only declared hour buckets and already named measures can be produced here.
SQL, enum values and history are never taken from the transformed phrases.
"""
import re
from functools import lru_cache

from apps.db.metric_query import MetricPlanError, _SNAPSHOT, normalize_full_period, postfix_filter_removal

_AM = ('早晨', '清晨', '早上', '上午', '凌晨', '早间')
_PM = ('下午', '午后', '傍晚', '晚上', '晚间')
_NIGHT = ('夜里', '夜间', '深夜', '午夜')
_PART = '(?:' + '|'.join(_AM + _PM + _NIGHT + ('中午',)) + ')'
_NUMBER = r'[零〇一二两三四五六七八九十百\d]+'
_SLOT = re.compile(
    # A day-part marker is itself a boundary, including immediately after
    # a weekday ending in a numeral. A bare number still needs a boundary.
    rf'(?:(?P<part>{_PART})|(?<![.\d负零〇一二两三四五六七八九十百]))\s*'
    rf'(?P<start>{_NUMBER})\s*(?P<u>点钟?|时)(?!间|刻|长|段|差)'
    rf'(?:\s*(?:至|到|~|～|-|—)\s*(?P<endpart>{_PART})?\s*'
    rf'(?P<end>{_NUMBER})\s*(?:点钟?|时)(?!间|刻|长|段|差))?'
)
_BAD_CLOCK = '请指定同一天内 0 到 23 点的整点小时段，跨午夜请分开查询。'


def _hour(digits, part):
    token = digits.replace('两','二').replace('〇','零')
    if re.fullmatch(r'[0-9]{1,2}', token):
        value = int(token)
    elif re.fullmatch(r'(?:[一二]?十[一二三四五六七八九]?|零?[一二三四五六七八九]|零)', token):
        tens, sep, ones = token.partition('十')
        table = '零一二三四五六七八九'
        if sep:
            value = (table.index(tens) if tens else 1)*10 + table.index(ones)
        else:
            value = table.index(token[-1])
    else:
        raise MetricPlanError(_BAD_CLOCK)
    if part in ('凌晨','早晨','早上','清晨','午夜','深夜','夜间','夜里','晚上','晚间','傍晚') and value==12:
        raise MetricPlanError('十二点存在歧义，请明确写成 0 点或中午 12 点。')
    if part in _PM and 1 <= value <= 11:
        value += 12
    elif part in _NIGHT and 6 <= value <= 11:
        value += 12
    elif part == '中午' and value in (1, 2):
        value += 12
    if (value > 23 or (part in _AM and value > 12)
            or (part in _PM and value < 12)
            or (part in _NIGHT and 6 <= value < 18)
            or (part == '中午' and not 11 <= value <= 14)):
        raise MetricPlanError(_BAD_CLOCK)
    return value


def normalize_hours(text, dimensions):
    clocks = [d for d in dimensions if d.get('range') == [0,23]
              and set(d.get('units',[])) & {'点','时'}]
    if not clocks or not _SLOT.search(text):
        return text
    if len(clocks) != 1:
        raise MetricPlanError('有多个小时维度，请明确时间口径。')
    unit = next(x for x in clocks[0]['units'] if x in ('点','时'))

    def convert(match):
        tail = text[match.end():].lstrip()
        if re.match(r'半|一刻|三刻|多|左右|整以前|整以后|[0-9零一二三四五六七八九十]+分',tail):
            raise MetricPlanError(_BAD_CLOCK)
        start = _hour(match['start'], match['part'])
        result = f'{start}{unit}'
        if match['end']:
            part = match['endpart']
            if not part and (match['part'] in _PM or (match['part'] in _NIGHT and start>=18)):
                part = match['part']
            end = _hour(match['end'], part)
            if end < start:
                raise MetricPlanError(_BAD_CLOCK)
            result += f'到{end}{unit}'
        return result

    result = _SLOT.sub(convert, text)
    # A time-basis modifier is valid only when named by this clock column.
    clock = clocks[0]
    for label in [clock['label'], *clock.get('aliases', [])]:
        base = label.removesuffix('小时')
        if len(base) >= 2 and base != label:
            result = re.sub(rf'(?<=\d{unit})\s*{re.escape(base)}的', '的', result)
    return re.sub(rf'(\d+{unit}到\d+{unit})之间',r'\1',result)


def clear_command(subject):
    return (r'(?:不限(?:制|定)?|不区分)\s*' + subject + r'(?:的)?(?:限制|筛选|条件)?'
            r'|(?:去掉|移除|清除|撤销|撤掉|解除|取消)\s*(?:对)?' + subject +
            r'(?:的)?(?:筛选条件|限制|筛选|条件)(?!的?原因)'
            r'|(?:去掉|清除|取消)' + subject + r'(?=[，,。；;！？?!]|$)'
            r'|' + postfix_filter_removal(subject))


@lru_cache(maxsize=512)
def _phrases(term):
    """Invert count and quantity morphology only for trusted catalog names."""
    forms = []
    if not re.fullmatch(r'[\u4e00-\u9fff]{2,24}', term):
        return forms
    kind = next((k for k in ('次数','数量','总数','总量','数','量') if term.endswith(k)), None)
    if not kind:
        return forms
    stem = term[:-len(kind)]
    if len(stem) < 2:
        return forms
    if kind in ('数','数量','总数'):
        classifiers = '个条' + stem[-1]
        forms.append(stem + r'(?:一共|总共|共)?有(?:几|多少)[' + classifiers + ']')
    if kind in ('次数','量','总量'):
        # Split a verb-object label at the quantity request. Preserve the
        # subject, e.g. a particular department or type of equipment.
        counter = r'(?:多少|几)(?:次|回)' if kind=='次数' else '多少'
        for i in range(1,len(stem)):
            prefix = stem[:i]
            forms.append(prefix + r'(?:了|过)?' + counter + stem[i:])
            if i>1:
                forms.append(prefix[:-1] + r'(?:一共|总共|合计|共)' + prefix[-1]
                             + r'(?:了|过)?' + counter + stem[i:])
    return tuple(re.compile(form) for form in forms)


def normalize_measures(text, entries):
    if not re.search('多少|几',text):
        return text
    edits = {}
    for name, key in entries:
        for pattern in _phrases(name):
            for found in pattern.finditer(text):
                prev = edits.setdefault(found.span(), (key,name))
                if prev[0] != key:
                    raise MetricPlanError('该问法对应多个统计口径，请指定指标名称。')
    # Prefer the fully qualified term. A shorter match must not strip its subject.
    stop = 0
    parts = []
    for start,end in sorted(edits,key=lambda span:(span[0],-span[1])):
        if start < stop:
            if end > stop:
                raise MetricPlanError('指标范围重叠，请分开描述。')
            continue
        parts.extend([text[stop:start],edits[start,end][1]])
        stop = end
    return ''.join(parts)+text[stop:]


_CONTINUE = re.compile(
    r'(?:保留|沿用|保持)(?:其他|其它|其余|剩余|别的)(?:的)?(?:筛选)?条件'
    r'|(?:其他|其它|其余|剩余|剩下|别的)(?:的)?(?:筛选)?(?:条件)?(?:都)?(?:不变|照旧|不动|(?:保持|按)原样)'
)
_RANKED = re.compile(
    r'\s*(?:(?P<degree>最[高低多少长短大小])\s*的?\s*(?:前\s*)?|(?:排名|排在)?前\s*)'
    r'(?P<n>[0-9一二两三四五六七八九十]+)\s*(?:个|家|名|种|座|条|台|项|类)?\s*的?\s*'
)


def _alternatives(words):
    return '(?:' + '|'.join(re.escape(s) for s in sorted(words, key=len, reverse=True)) + ')'


_TOPIC = re.compile(
    r'(?:^|(?<=[，,。；;]))\s*(?:对于|针对|关于|就|从)\s*'
    r'(?:现有|已有|当前|[这那]一?(?:份|套|批|组)|本批)的?(?:记录表?|数据集?|报表)(?:而言|来看|来说)?\s*[,，；;。]'
)
_SHIFT = re.compile(r'(?:(?:时间|日期)\s*)?(?:往|向)\s*([前后])\s*(?:再\s*)?(?:推|移|移动)\s*(?:一|1)\s*个?月(?!份?\s*[底初末旬])')


def blank_measure_units(text, spans, measures):
    """Consume a stated native unit only on the immediately preceding measure."""
    for _, end, key in spans:
        units = measures[key].get('units')
        if not units:
            continue
        suffix = re.match(r'\s*(?:是|有|为)?\s*多少\s*' + _alternatives(units)
                          + r'(?=\s*(?:$|[，。；！？,.;?!]|呢|和|以及|、))', text[end:], re.I)
        if suffix:
            text = text[:end] + ' ' * suffix.end() + text[end+suffix.end():]
    return text


def _topic_boundary(match):
    # Preserve a snapshot referent across a clause boundary only if the next
    # phrase supplies a coverage predicate recognized by the period grammar.
    tail = match.string[match.end():]
    if re.match(_SNAPSHOT, '这份数据'+tail):
        return '这份数据'
    return match[0][-1]


_SEQUENCE = re.compile(
    r'(^|[，,。；;])\s*(?:请)?(?:先|首先|然后|接着)\s*'
    r'(?=(?:把|将)[^，,。；;？！]{1,120}(?:剔除|排除|移除|去掉|撤掉|取消|换成|改为)'
    r'|(?:排除|剔除|仅保留|只保留|取消|去掉|保留))'
)


def normalize_request(text, cat):
    """Only recognize a row noun, a creation action and a route when declared."""
    text = _TOPIC.sub(_topic_boundary, text)
    text = _SEQUENCE.sub(r'\1',text)
    text = _SHIFT.sub(lambda m: '上个月' if m[1]=='前' else '下个月', text)
    text = re.sub(r'([这那])(?:一|1)([个项条])(?=(?:筛选|条件|限制))',r'\1\2',text)
    protected = (term for d in cat['dimensions'].values()
                 for group in d.get('values',{}).values() for term in group)
    text = normalize_full_period(text, protected)
    text = re.sub(r'(?:拿|用)?全部历史(?:都算上|都计入|都包括在内)?','全部历史',text)
    text = _CONTINUE.sub('其他条件不变', text)
    entity = cat.get('entity')
    if not entity:
        return text
    noun = _alternatives(entity['names'])
    if entity.get('actions'):
        action = _alternatives(entity['actions'])
        # A route marker binds only to a value of this specific dimension.
        # Keep that value in place for the typed filter parser.
        if entity.get('via'):
            route = cat['dimensions'][entity['via']]
            names = _alternatives(term for terms in route['values'].values() for term in terms)
            text = re.sub(rf'(?:通过|经由)\s*(?={names}\s*{action}的?\s*{noun})', '', text)
        text = re.sub(rf'{action}的?\s*(?={noun})', '', text)
    count = cat['metrics'][entity['count']]['label']
    # A classifier can stand before or after the object. Match the complete
    # quantity request so a different unit (e.g. money or people) survives.
    total = r'(?:(?:一共|总共|合计|共)\s*)?'
    # Only count occurrences of a declared row noun. Lifecycle actions
    # still require an explicit catalog binding.
    occurrence = r'(?:(?:记录|记|发生)了?\s*)?'
    number = r'(?:有\s*)?(?:多少|几)\s*[个件条张笔份单次台]?'
    stop = r'(?=\s*(?:[，,。；;？?!！]|$|和|以及|及|呢|吗|按))'
    phrase = rf'(?:{total}{occurrence}{number}\s*{noun}|{noun}\s*{total}{occurrence}{number}){stop}'
    return re.sub(phrase, lambda _: count, text)


_YEARS = re.compile(
    r'(?<!\d)((?:19|20)\d{2})\s*(?:年度?)?\s*(?:到|至|~|～|—|–|-)\s*'
    r'((?:19|20)\d{2})\s*年度?'
    r'(?!\s*(?:\d{1,2}\s*[月日号]|[上下]半年|第?[一二三四1-4]季度))'
)


_JOINED_YEARS = re.compile(
    r'(?<!\d)((?:19|20)\d{2})年度?\s*(?:和|与|及|、)\s*((?:19|20)\d{2})年度?'
    r'(?!\s*(?:\d{1,2}\s*[月日号]|[上下]半年|第?[一二三四1-4]季度|至|到))'
    r'(?:这[两二2]年)?(?:(?:合|加)起来)?'
)


def normalize_year_ranges(clock):
    """Lower only continuous calendar years to the existing range grammar."""
    def adjacent(match):
        if int(match[2])!=int(match[1])+1:
            raise MetricPlanError('年份必须连续且按先后顺序给出。')
        return f'{match[1]}年至{match[2]}年'
    clock = _JOINED_YEARS.sub(adjacent,clock)
    return _YEARS.sub(lambda m: f'{m[1]}年1月至{m[2]}年12月',clock)


def blank_row_subject(text, entity, metrics):
    """Remove standalone row nouns only alongside a separately recognized measure."""
    if not entity or not metrics:
        return text
    noun = _alternatives(entity['names'])
    return re.sub(rf'{noun}(?=\s*(?:的|[，,。；;？?!！]|$))', ' ', text)



_NUM = r'[0-9一二两三四五六七八九十]+'
_CLASSIFIER = r'(?:个|家|名|种|座|条|台|项|类)?'
_DEGREE = r'最[高低多少长短大小]'


def _grouped_rank(text, metrics, dimensions):
    """Resolve a superlative and an explicit group, in either word order."""
    if len(metrics)!=1 or '按' not in text:
        return text
    left,right,_ = metrics[0]
    before,after = text[:left],text[right:]
    aliases = {term:i for i,dim in enumerate(dimensions) for term in [dim['label'],*dim.get('aliases',[])]}
    axis = _alternatives(aliases)
    group = rf'按(?P<axis>{axis})(?:排名|分组|统计|看|查)?'
    count = rf'(?P<count>{_NUM}){_CLASSIFIER}'
    stop = r'(?=\s*(?:[，。；！？,.;?!]|$|保留))'
    def order(degree,n):
        direction = '升序' if degree in ('最低','最少','最短','最小') else '降序'
        return f'{direction}取前{n}名'
    # An interrogative can bind the quantity before the measure.
    ask = re.search(rf'(?:{group}\s*[，,]?\s*)?哪{count}(?P<target>{axis})的?$',before)
    degree = re.match(rf'({_DEGREE}){stop}',after)
    if ask and degree:
        if ask['axis'] and aliases[ask['axis']]!=aliases[ask['target']]:
            raise MetricPlanError('排名对象与分组维度不一致。')
        return (before[:ask.start()]+'按'+ask['target']+'统计'+text[left:right]
                +order(degree[1],ask['count'])+after[degree.end():])
    # A measure can precede its group. Repeated axis nouns must agree.
    suffix = re.match(rf'\s*[，,]?\s*{group}(?:找出|选出|列出)?(?:排名)?前{count}的?(?P<target>{axis}){stop}',after)
    if suffix:
        if aliases[suffix['axis']]!=aliases[suffix['target']]:
            raise MetricPlanError('请明确一个排名维度。')
        return (before+'按'+suffix['axis']+'统计'+text[left:right]+order(None,suffix['count'])+after[suffix.end():])
    if re.search(group,before):
        # More than one axis is handled by the downstream group/rank checks.
        limit = re.match(rf'\s*[，,]?\s*(?:取|列出|选出)?(?P<degree>{_DEGREE})的?(?:前)?{count}{stop}',after)
        if limit and ('取' in limit[0] or '前' in limit[0] or
                      re.search(r'[个家名种座条台项类]$',limit[0])):
            prefix = re.sub(r'(?:排|排个)(?:一下|序|名)\s*$','',before)
            return prefix+text[left:right]+order(limit['degree'],limit['count'])+after[limit.end():]
    return text


def _extreme_order(text, metrics, measures):
    """A leading degree can specify order on one declared maximum/minimum.

    A bound is mandatory. It cannot change the aggregate, add a sort to an
    unrelated field, or override another direction in the same request.
    """
    if len(metrics)!=1:
        return text
    left,right,key = metrics[0]
    degree = re.search(r'(最[高低大小多少])\s*的\s*$',text[:left])
    if not degree or not re.match(r'\s*[，,；;]?\s*(?:取|选|列出)?前\s*'+_NUM,text[right:]):
        return text
    descending = degree[1] in ('最高','最大','最多')
    if measures[key]['op'] != ('max' if descending else 'min'):
        raise MetricPlanError('请把指标本身的统计口径和排名方向分开说明。')
    direction = '降序' if descending else '升序'
    return text[:degree.start()]+text[left:right]+direction+text[right:]


def normalize_rank(text, metrics, dimensions, measures):
    """Turn a bounded metric superlative followed by a named axis into explicit sort."""
    if not metrics or ('最' not in text and '前' not in text):
        return text
    # A degree attached to a list cannot pick one of its members.
    # An explicit second mention after an order cue is not a list.
    for (_,end,previous),(start,stop,current) in zip(metrics,metrics[1:]):
        if previous==current or not re.fullmatch(r'\s*(?:以及|和|及|与|、|还有)\s*',text[end:start]):
            continue
        match = _RANKED.match(text,stop)
        if match and match['degree']:
            raise MetricPlanError('并列指标的排名依据不明确，请指定按哪个指标排序。')
    ranked = _extreme_order(text,metrics,measures)
    if ranked!=text:
        return ranked
    dimensions = tuple(dimensions)
    rewritten = _grouped_rank(text, metrics, dimensions)
    if rewritten!=text:
        return rewritten
    axes = sorted({word for d in dimensions for word in [d['label'], *d.get('aliases', [])]},
                  key=len, reverse=True)
    edits = []
    for _, end, _ in metrics:
        rank = _RANKED.match(text, end)
        if not rank:
            continue
        axis = next((word for word in axes if text.startswith(word, rank.end())), None)
        if not axis:
            continue
        if not rank['degree'] and axis in ('年','月','月份','天','日','季度','小时'):
            raise MetricPlanError('请区分日期范围与按指标排序的时间分组。')
        end_axis = rank.end() + len(axis)
        if end_axis < len(text) and not re.match(r'[\s，。？；！,.;?!、]|并|及|和|分别|保留', text[end_axis:]):
            continue
        if any(a < end_axis and b > end for a, b, _ in metrics):
            continue
        direction = '升序' if rank['degree'] in ('最低','最少','最短','最小') else '降序'
        edits.append((end, end_axis, f"{direction}取前{rank['n']}名", axis))
    if len(edits) > 1:
        raise MetricPlanError('一次只能指定一个全局排名。')
    if not edits:
        return text
    start, end, replacement, target = edits[0]
    # A retrieval verb between the group and the ranking measure is local
    # to this rank. Keep all preceding output mentions, in user order.
    left = next(a for a,b,_ in metrics if b == start)
    group = re.search(r'按(?:照)?(' + _alternatives(axes) + r')\s*(找出|选出|挑出)\s*$',text[:left])
    if group:
        if not any({target,group[1]} <= {d['label'],*d.get('aliases',[])} for d in dimensions):
            raise MetricPlanError('排名对象与分组维度不一致。')
        return text[:group.start()] + '按' + group[1] + '统计' + text[left:start] + replacement + text[end:]
    return text[:start] + replacement + '，按' + target + text[end:]
