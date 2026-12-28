"""Declarative, single-grain summaries. Only trusted metadata supplies identifiers.

There are no table names, SQL fragments, literals or arbitrary predicates in the
model contract. A new domain supplies a catalog and an already aligned fact view.
"""
import datetime as dt
import re
from typing import NamedTuple

from sqlglot import exp

from apps.db.spoken_scope import (blank_measure_units, blank_row_subject, clear_command, normalize_hours,
                                  normalize_measures, normalize_rank, normalize_request, normalize_year_ranges)

from apps.db.metric_query import (MetricPlanError, _ALL_HISTORY, _FULL_PERIOD, _KEEP_GROUPS, _NEW_TOPIC, _ROUNDING, _RECENT_MONTHS,
                                  _ORDER_DIRECTION, _RELATIVE_MONTH, _month_turn, _month_shift, _period_parts,
                                  _rank_limit, _rounding, _topic_history, _single_month, postfix_filter_removal)


def require(ok, message='业务配置不完整或不合法。'):
    if not ok:
        raise MetricPlanError(message)


def identifier(name):
    return isinstance(name, str) and re.fullmatch('[a-z][a-z0-9_]{0,62}', name)


def names(rule):
    return [rule['label'], *rule.get('aliases', [])]


def validate(cat):
    try:
        return _validate(cat)
    except MetricPlanError:
        raise
    except (AttributeError,KeyError,TypeError,ValueError) as error:
        raise MetricPlanError('业务目录结构、日期或字段定义有误。') from error


def _validate(cat):
    """Validate at the binding boundary, before reading a model plan."""
    require(isinstance(cat, dict) and cat.get('kind') == 'fact-v1')
    require(set(cat)<={'id','schema','kind','table','metrics','date','coverage','date_grain','dimensions','unavailable','entity'})
    require(all(identifier(cat.get(key)) for key in ('table','schema','date')))
    require(isinstance(cat.get('id'),str) and re.fullmatch('[a-z][a-z0-9_-]{0,55}',cat['id']))
    dims, metrics = cat.get('dimensions'), cat.get('metrics')
    require(isinstance(dims,dict) and isinstance(metrics,dict) and 1 <= len(metrics) <= 64)
    require(not dims.keys() & metrics.keys() and len(dims) <= 16)
    start, end = cat['coverage']
    require(all(isinstance(day,str) and dt.date.fromisoformat(day).isoformat()==day for day in (start,end)) and start<end)
    require(cat.get('date_grain','day') in ('day','month'))
    _check_grain(cat,start,end)
    seen = {}
    for key, spec in {**dims, **metrics}.items():
        require(identifier(key) and isinstance(spec,dict) and identifier(spec.get('column')))
        require(isinstance(spec.get('aliases', []),list))
        for token in names(spec):
            require(isinstance(token,str) and 0 < len(token) <= 60)
            require(seen.setdefault(token.casefold(),key)==key, '目录中存在歧义名称。')
        if key in metrics:
            if 'units' in spec:
                require(isinstance(spec['units'],list) and 1<=len(spec['units'])<=12 and
                        all(isinstance(u,str) and re.fullmatch(r'[\w%°℃·/³²]{1,20}',u) for u in spec['units']))
            require(spec['op'] in ('sum','count','distinct','avg','max','min','percent','per_day','ratio'))
            if spec['op'] in ('percent','ratio'):
                require(identifier(spec.get('denominator')))
            continue
        if 'values' in spec:
            require('range' not in spec and isinstance(spec['values'],dict) and len(spec['values']) <= 128)
            for value, terms in spec['values'].items():
                require(isinstance(value,str) and isinstance(terms,list) and terms)
                for term in terms:
                    require(isinstance(term,str) and term and seen.setdefault(term,(key,value))==(key,value))
        if 'range' in spec:
            lo, hi = spec['range']
            require(type(lo) is int and type(hi) is int and 0 <= lo <= hi <= 10**7)
            require(all(isinstance(unit,str) and unit for unit in spec.get('units',[])))
    if 'entity' in cat:
        entity = cat['entity']
        require(isinstance(entity,dict) and set(entity) <= {'count','names','actions','via'})
        count = entity.get('count')
        require(count in metrics and metrics[count]['op']=='count','对象计数必须绑定非空行标识的计数指标。')
        if 'via' in entity:
            require(entity['via'] in dims and dims[entity['via']].get('values') and entity.get('actions'))
        for prop in ('names','actions'):
            terms = entity.get(prop,[])
            require(isinstance(terms,list) and len(terms)<=24 and (prop!='names' or terms))
            for term in terms:
                require(isinstance(term,str) and term.strip()==term and 1<=len(term)<=40)
                require(term.casefold() not in seen and term not in seen,'业务对象与其他字段名称冲突。')
                seen[term.casefold()] = prop
    require(isinstance(cat.get('unavailable',{}),dict))
    for rule in cat.get('unavailable',{}).values():
        require(isinstance(rule.get('words'),list) and rule['words'] and
                all(isinstance(token,str) and token for token in rule['words']) and
                isinstance(rule['message'],str))
    return cat


def _subject(dim):
    return '(?:'+'|'.join(re.escape(x) for x in sorted(names(dim),key=len,reverse=True))+')'



def _group_comparison(text,cat):
    """Descriptive side-by-side metrics require an explicit categorical group.

    A delta, comparison of periods or an implicit split still fails the
    ordinary policy and scope checks.
    """
    if '对比' not in text:
        return text
    for dim in cat['dimensions'].values():
        if not dim.get('values'):
            continue
        pattern = r'按('+_subject(dim)+r')\s*对比(?=\S)'
        match = re.search(pattern,text)
        if not match:
            continue
        values = _tokens(text[:match.start()],[(n,v) for v,terms in dim['values'].items() for n in terms])
        if len({v for _,_,v in values})<2:
            continue
        if any(not _LIST_SEP.fullmatch(text[x[1]:y[0]]) for x,y in zip(values,values[1:])):
            continue
        start=values[0][0]
        if _NEGATIVE.search(text[:start]):
            continue
        return text[:start]+'只看'+text[start:match.start()]+'按'+match[1]+'统计'+text[match.end():]
    return text


def refusal(q,cat):
    if not q.strip() or len(q)>1600:
        return '请给出长度适中的单个统计问题。'
    q=_group_comparison(q,cat)
    if re.search(r'写入|删除|改表|修改数据|更新数据|导出明细|实时|预测|同比|环比|增长|涨幅|差额|增幅|对比|比较|趋势预测',q):
        return '仅支持历史汇总查询，不能修改数据、预测或计算跨期间变化。'
    # Treat a named filter removal as syntax, not as an unavailable
    # business event. Keep the original text for the typed scope parser.
    q=re.sub(r'清除全部筛选|不限定任何条件|取消全部筛选',' ',q)
    # A date reset can share a verb with a business event. Mask only
    # the recognized command for vocabulary checks, leaving any event
    # elsewhere in the sentence visible to the refusal guard.
    q=_FULL_PERIOD.sub(lambda m: ' ' if m['reset'] else m[0],q)
    for dim in cat['dimensions'].values():
        if 'range' in dim or 'values' in dim:
            q=re.sub(clear_command(_subject(dim)),' ',q)
    # Check the removal verb in its syntactic role before consulting
    # event vocabulary. Only catalog fields may form a list here.
    if any(w.casefold() in q.casefold() for rule in cat.get('unavailable',{}).values()
           for w in rule['words']):
        # Distinguish an explicit sort instruction from a missing
        # business dimension whose name overlaps a registered metric.
        entries=[(label,key) for key,spec in cat['metrics'].items() for label in names(spec)]
        mask=[(start-1,start) for start,end,_ in _tokens(q,entries)
              if start and q[start-1]=='按' and _ORDER_DIRECTION.match(q,end)]
        q=_blank(q,mask)
        parts=re.split(r'([，,；;。？！?!])',q)
        for i in range(0,len(parts),2):
            cmd=_COMMAND.fullmatch(parts[i].strip())
            if cmd and (body:=_removal_target(cmd)):
                try:
                    _bound_targets(body.strip(),None,cat,True)
                except MetricPlanError:
                    continue
                parts[i]=body
        q=''.join(parts)
    for spec in cat.get('unavailable',{}).values():
        if any(w.casefold() in q.casefold() for w in spec['words']):
            return spec['message']
    return None


def _tokens(text, entries):
    """Choose longest non-overlapping catalog terms, preserving user order."""
    spans=[]
    for term, code in entries:
        for match in re.finditer(re.escape(term),text,re.I):
            spans.append((*match.span(),code))
    selected=[]
    for start,end,code in sorted(spans,key=lambda s:(s[0]-s[1],s[0])):
        if not any(left<end and start<right for left,right,_ in selected):
            selected.append((start,end,code))
    return sorted(selected)


def _blank(text, spans):
    for start,end,*_ in spans:
        text=text[:start]+' '*(end-start)+text[end:]
    return text


def unique(seq):
    return list(dict.fromkeys(seq))


_NEGATIVE = re.compile(r'(?:排除|不含|剔除|不包括|不计入|不算|不是|非|不要|除去)\s*$')
_LIST_START = re.compile(r'(?:只看|只算|只统计|仅看|仅限|仅统计|限定|筛选|选取|包含|包括)\s*$')
_LIST_SEP = re.compile(r'\s*(?:以及|或者|和|与|及|或|、)\s*')
_OUTSIDE = re.compile(r'\s*(?:之外|以外)(?:的)?\s*')
_RESTRICT = re.compile(r'\s*(?:后|[，,])\s*(?:只看|仅看|只统计|仅统计|仅限)\s*')


_POST_EXCLUDE = re.compile(
    r'\s*(?:排除|剔除|除去)(?:掉)?(?:之?后)?(?=\s*(?:[，,。；;！？?!]|$|再查|再看|剩下|剩余|其余))'
    r'(?:\s*[，,]?\s*(?:剩下|剩余|其余)的)?'
)


def _enumerated(text, values, key, subject, summed):
    """Parse clauses over one enum. Do not expand complements to the known vocabulary."""
    items = [item for item in values if item[2][0] == key]
    spans = []
    condition = None
    subtract = False
    pos = 0
    while pos < len(items):
        start, end, (_, value) = items[pos]
        prefix = text[:start]
        neg = _NEGATIVE.search(prefix)
        explicit = _LIST_START.search(prefix)
        bound = re.search(subject+r'\s*(?:是|为|等于|=)\s*$', prefix)
        group = [value]
        connectors = set()
        pos += 1
        while pos < len(items):
            a, b, (_, other) = items[pos]
            link = text[end:a]
            if not _LIST_SEP.fullmatch(link):
                break
            connectors.add('or' if '或' in link else 'and')
            group.append(other)
            end = b
            pos += 1
        group = unique(group)
        outside = _OUTSIDE.match(text,end)
        require(len(connectors)<=1 and not (outside and (neg or 'or' in connectors)),
                '请拆分混合的包含、排除或选择条件。')
        post = _POST_EXCLUDE.match(text,end)
        if post:
            # A postposed exclusion must govern the complete list, never
            # just the last member of a cross-field or partial list.
            require(not (neg or bound or explicit or outside or 'or' in connectors)
                    and re.search(r'(?:^|[，,。；;]|把|将)\s*$',prefix),
                    '请明确同一维度下要排除的取值。')
            subtract = True
            end = post.end()
        negative = bool(neg or outside or post)
        # A joint total over named members is explicit only when the
        # following catalog measure is additive and the user says so.
        together = (connectors=={'and'} and not negative and any(
            end<=a and re.fullmatch(r'\s*的?\s*',text[end:a]) and
            re.search(r'(?:合计|加起来|合起来)',text[a:b]+text[b:b+3])
            for a,b in summed))
        require(not connectors or negative or explicit or bound or together,
                '多个同类值请明确只看哪些值，或明确要排除的值。')
        if outside:
            end = outside.end()
            marker = re.search(r'除\s*$',prefix)
            if marker:
                start = marker.start()
        if neg or bound:
            start = (neg or bound).start()
        # A following positive value narrows the result only if it belongs to
        # the same dimension and is not one of the values explicitly excluded.
        narrow = _RESTRICT.match(text,end) if neg or post else None
        if negative and pos < len(items):
            a, b, (_, keep) = items[pos]
            if (outside and a==end) or (narrow and narrow.end()==a):
                require(keep not in group,'同一筛选值不能同时包含和排除。')
                group, negative, end = [keep], False, b
                pos += 1
        if negative:
            following = next((a for a,_,(axis,_) in values if a>=end and axis!=key), None)
            require(following is None or not ((outside and following==end) or
                    _LIST_SEP.fullmatch(text[end:following])),
                    '跨维度的排除条件不明确，请逐个说明。')
        if len(group)==1:
            item = ['ne' if negative else 'eq',group[0]]
        else:
            item = ['not_in' if negative else 'in',group]
        require(not condition or condition==item,'多个条件指向同一字段，请明确要使用的筛选。')
        condition = item
        location = re.match(r'(?:里面|当中|里(?!程|数)|下(?=的|[，,。]))', text[end:])
        spans.append((start,end+(location.end() if location else 0)))
    return condition,spans,subtract


def _subtract(previous, removal):
    """A subtractive edit operates on the active set, not on all rows."""
    op, old = previous
    items = [old] if op in ('eq','ne') else old
    mode, value = removal
    require(mode in ('ne','not_in'), '请拆开排除与指定新值的操作。')
    excluded = [value] if mode=='ne' else value
    if op in ('eq','in'):
        rest = [item for item in items if item not in excluded]
        require(rest, '已排除上轮所选全部取值，请明确新的筛选范围。')
        return ['eq',rest[0]] if len(rest)==1 else ['in',rest]
    require(op in ('ne','not_in'), '无法在该维度上应用排除条件。')
    denied = unique(items+excluded)
    return ['ne',denied[0]] if len(denied)==1 else ['not_in',denied]


def _enum_tokens(text, dimensions):
    """Match a value and an optional qualifier from its own dimension.

    Consider complete phrases before selecting the longest span. An alias
    ending with the first part of the qualifier must not split that word.
    """
    entries = {}
    for key, dim in dimensions.items():
        for value, terms in dim.get('values', {}).items():
            for term in terms:
                if term not in text:
                    continue
                target = (key, value)
                for suffix in ('', *names(dim)):
                    phrase = term + suffix
                    if phrase in text:
                        require(entries.setdefault(phrase, target) == target,
                                '这个名称对应多个筛选值，请明确维度和取值。')
    return _tokens(text, entries.items())


def _filters(text, cat, prior, summed=()):
    """Only user-bound enums and finite integers can become predicates."""
    filters=dict(prior)
    subtract=set()
    if re.search(r'清除全部筛选|不限定任何条件|取消全部筛选',text):
        filters.clear()
    # A field name inside a clear instruction is a target, not a value.
    # Preserve offsets and scan the rest so real conflicts still fail closed.
    clear_by_key = {
        key: list(re.finditer(clear_command(_subject(dim)), text))
        for key, dim in cat['dimensions'].items() if 'range' in dim or 'values' in dim
    }
    field_spans = [m.span() for matches in clear_by_key.values() for m in matches]
    # Resolve explicit grouping labels before nested value aliases. Only
    # mask the label itself: a second, separate value remains a predicate.
    for dim in cat['dimensions'].values():
        if 'values' in dim:
            label = r'(?:按(?:照)?|以|逐|每个?|各个?|分)\s*(' + _subject(dim) + ')'
            field_spans.extend(m.span(1) for m in re.finditer(label,text))
    values=_enum_tokens(_blank(text,field_spans),cat['dimensions'])
    # A source and replacement are not a list of filter values. Consume the
    # source only after checking the previously bound equality and its axis.
    removed=set()
    for left,right in zip(values,values[1:]):
        start,end,(axis,old)=left
        if not re.fullmatch(r'\s*(?:换成|换为|改为|改成|替换为)\s*',text[end:right[0]]):
            continue
        require(axis==right[2][0] and filters.get(axis)==['eq',old]
                and not re.search(r'排除|不含|剔除|不要|非\s*$',text[max(0,start-4):start]),
                '替换前的条件必须与上文同一维度的筛选值一致。')
        removed.add(start)
        text=_blank(text,[(start,right[0])])
    values=[item for item in values if item[0] not in removed]
    for key,d in cat['dimensions'].items():
        subject=_subject(d)
        if not ('values' in d or 'range' in d):
            continue
        clear=clear_by_key[key]
        constraint,spans,post=_enumerated(text,values,key,subject,summed)
        if post and key in filters:
            subtract.add(key)
        spans.extend(match.span() for match in clear)
        # 'other <axis>' refers to a complement only when that same axis
        # was explicitly excluded here. It must never create a new group.
        if 'values' in d:
            for rest in re.finditer(r'(?:其他|其余|其它|剩余)的?\s*'+subject,text):
                require(constraint and constraint[0] in ('ne','not_in') and
                        not re.search(r'(?:按|各|每|分)\s*$', text[:rest.start()]),
                        '请先指明本维度中要排除的值，或明确按该维度分组。')
                spans.append(rest.span())
        if 'range' in d:
            units='(?:'+'|'.join(map(re.escape,d.get('units',[])))+')'
            patterns=[subject+r'\s*(?:为|是|等于|=|在|从)\s*(\d+)(?:\s*(?:至|到|~|-)\s*(\d+))?']
            if d.get('units'):
                patterns += [r'(?<![\d.-])(\d+)\s*'+units+r'(?:\s*(?:至|到|~|-)\s*(\d+)\s*'+units+r')?']
            for pattern in patterns:
                for match in re.finditer(pattern,text):
                    start,end=match.span()
                    if any(x<=start<y for x,y in spans):
                        continue
                    lo=int(match[1]); hi=int(match[2] or match[1])
                    require(d['range'][0]<=lo<=hi<=d['range'][1] and not constraint,
                            '数值筛选范围无效或冲突，请检查起止值。')
                    require(not re.search(r'排除|不含|除去|剔除|不要',text[max(0,start-4):start])
                            and not re.match(r'前|后|以前|以后|以上|以下|以内|[.:：]\d',text[end:]),
                            '请明确单个值或闭区间。')
                    constraint=['between',lo,hi] if match[2] else ['eq',lo]
                    spans.append(match.span())
        require(not (constraint and clear),'不能同时指定并清除同一条件。')
        if clear:
            filters.pop(key,None)
        if constraint:
            filters[key]=constraint
        text=_blank(text,spans)
        if re.search(subject+r'\s*(?:为|是|在|等于|=)\s*[^，,。；;？?\s]',text):
            raise MetricPlanError('请使用目录中已定义的筛选值。')
    if re.search(r'大于|小于|超过|高于|至少|不到|以上|以下|多于|少于|低于|[<>=]|或者|且不|排除|不包含|不含|剔除',text):
        raise MetricPlanError('当前条件未完整识别，请使用已定义维度的精确值或范围。')
    return filters,text,subtract


def _axes(text,cat,metric_spans):
    terms=[(token,k) for k,d in cat['dimensions'].items() for token in names(d)]
    spans=_tokens(_blank(text,metric_spans),terms)
    used=[]
    for start,end,key in spans:
        before,after=text[:start],text[end:]
        if before and re.search(r'[\d一二两三四五六七八九十上下次]$',before) and text[start:end] in ('月','日','年'):
            continue
        if re.search(r'(?:按|以|各|逐|每|每个|分|分组|列出|返回|依次列|列|统计|按顺序给出|给出|展示|、|和|及|与)\s*$',before) or re.match(r'(?:分组|维度|分别|分布|升序|降序|排名|、)',after):
            breakdown=re.match(r'拆开(?:来)?(?=看|查|统计|列出|展示|算)',after)
            used.append((start,end+(breakdown.end() if breakdown else 0),key))
    for intent in re.finditer(r'(?:按|以)([^，。；？,;?]{1,16}?)(?:分组|维度|分别统计|拆分)',text):
        require(any(intent.start()<=a<intent.end() for a,_,_ in used),'该分组字段未在业务目录中定义。')
    return used


def _check_grain(cat,begin,end):
    # Monthly facts carry the first day solely as a period key. Applying
    # a partial date range to it would count a full month or lose it.
    if cat.get('date_grain')=='month':
        require(begin.endswith('-01') and end.endswith('-01'),
                '该数据按月汇总，请使用完整的自然月或由整月组成的时间范围。')


def _date_bound(value):
    require(isinstance(value,str) and len(value) in (7,10))
    return value+'-01' if len(value)==7 else value


# Only remove a qualifier after its parser accepted it. Stray business
# nouns, negations and unknown values must never turn into an unfiltered sum.
_CONNECTORS=re.compile(
    r'请问|请帮我|帮我|给我(?=看|查|算|列)|(?:也)?列一下|查看|查询|查一下|算一下|看一下|看一看|看看|算出|计算|统计|汇总|找一下|找出|选出|挑出|'
    r'改到|改成|改为|改查|换成|换到|改看|切换到|继续|沿用|保持|仍然|不变|其余|其他|条件|截至|截止到?|直到|直至|'
    r'清除全部筛选|不限定任何条件|取消全部筛选|限定|筛选|只看|仅看|只算|只统计|只考虑|仅统计|仅限|其中|只要|'
    r'按顺序|按照|根据|分组|分别|分布|维度|拆分|分开|每个|每一|各个|逐个|排序|排名|排列|依次|全年|全月|'
    r'列出来?|显示|展示|输出|列为|给出|返回|提供|以及|加上|同时|并且|分别为|数据|记录|'
    r'是多少|有多少|多少|如何|合计|总计|一共|各自|期间|范围内|作为基准|为基准|为参照|'
    r'[请查算看问了呢吗那么把将这仅只的在中内是有为和与及且并再按以分每各逐列取从至到、，。？！；：,.:?;!\s~～—–]'
)


def _check_terms(clock,stated,month,window,bound):
    rest=_NEW_TOPIC.sub(' ',clock)
    # A discourse marker is safe at the start of a clause. Between two
    # requested fields it may instead introduce a disjunction.
    rest=re.sub(r'(^|[，,。；;])\s*(?:依然|还是|仍旧|照旧)(?=\s*(?:只|仅|按|查|统计|看|继续|沿用|保持))',r'\1',rest)
    if '全年' in rest or '全月' in rest:
        size=12 if '全年' in rest else 1
        require(len(window[0])==7 and _month_shift(window[0],size)==window[1] and
                (size==1 or window[0].endswith('-01')),'时间粒度不一致。')
    for rule in (_RELATIVE_MONTH,_RECENT_MONTHS,_ALL_HISTORY,_ROUNDING,_ORDER_DIRECTION,_KEEP_GROUPS):
        rest=rule.sub(' ',rest)
    if month and month['same_year']:
        rest=re.sub(r'同年\s*\d{1,2}\s*月份?', ' ',rest)
    if stated:
        rest=re.sub(r'(?:19|20)\d\d-\d{1,2}(?:-\d{1,2})?|(?:19|20)\d\d\s*年|\d{1,2}\s*(?:月份?|日|号)|第?[一二三四1-4]季度|[上下]半年',' ',rest)
    if bound:
        rest=re.sub(r'(?:前|最[高低多少]的?|top)\s*[\d一二两三四五六七八九十]+\s*(?:个|名|条|行)?',' ',rest,flags=re.I)
    rest=re.sub(r'(?:这|该)(?:半年|一年|个月|个季度)',' ',rest)
    if re.search(r'该月|当月',rest):
        require(len(window[0])==7 and _month_shift(window[0],1)==window[1],'缺少单月依据。')
        rest=re.sub('该月|当月',' ',rest)
    require(not _CONNECTORS.sub('',rest),'存在无法确认的业务字段或条件，请明确指标、日期及筛选值。')



class _ScopeEdits(NamedTuple):
    """All targets refer to the same input snapshot. None denotes time."""
    preserve: frozenset
    drop: frozenset
    exclusive: bool
    only_time: bool

    def inherit(self, filters):
        return {k:v for k,v in filters.items()
                if k not in self.drop and (not self.exclusive or k in self.preserve)}

    def check(self, prior, filters, window):
        require(not self.drop.intersection(filters),'不能同时移除和指定相同筛选。')
        if self.exclusive:
            require(filters==self.inherit(prior['filters']),'单独保留与修改筛选条件有冲突。')
        for key in self.preserve:
            value = window if key is None else filters.get(key)
            expected = prior['period'] if key is None else prior['filters'][key]
            require(value==expected,'不能同时保留和修改同一字段。')


_COLLECTIVE = r'(?:都|均|一起|一并|同时)?'
_CLEAR = r'(?:移除|去掉|拿掉|撤销|撤掉|解除|取消|清除)'
_CONDITION = r'(?:筛选条件|筛选|条件|限制)'
_COMMAND = re.compile(
    r'(?:请)?(?:把|将)?(?:'
    r'(?P<only>只|仅)?保留(?P<lead>.+)'
    r'|(?P<trail>.+?)' + _COLLECTIVE + r'(?:仍然|仍)?(?:(?P<sole>只|仅)保留|(?:保持)?(?:不变|照旧|不动)(?:保留)?|保留|保持原样)'
    r'|' + _COLLECTIVE + _CLEAR + r'(?:对)?(?P<remove>.+?' + _CONDITION + r')'
    r'|(?:对)?(?P<post>.+?' + _CONDITION + r')' + _COLLECTIVE + r'(?:先)?' + _CLEAR + r'(?:吧|了)?'
    r'|(?P<end>.+?)' + _COLLECTIVE + _CLEAR + _CONDITION + r')'
)
_QUALIFIER = re.compile(
    r'\s*(?:的|[这那]?(?P<number>\d{1,2}|[一二两三四五六七八九十])?[个条项])?' + _CONDITION + r'$'
)
_JOIN = re.compile(r'\s*(?:以及|还有|和|与|及|、)\s*')


def _removal_target(command):
    return command['remove'] or command['post'] or command['end']


def _bound_targets(body, prev, cat, removing):
    """Use complete catalog spans before interpreting list separators."""
    aliases = {}
    if not removing:
        for term in ('时间','日期','时间范围','日期范围'):
            aliases[term]={None}
        if _single_month(prev['period']):
            aliases['月份']={None}
    # The preflight pass has vocabulary but no session. The actual
    # operation always rebinds against active filters, never the catalog.
    for key,dim in cat['dimensions'].items():
        if not ('range' in dim or 'values' in dim) or (prev is not None and key not in prev['filters']):
            continue
        condition = prev['filters'][key] if prev is not None else None
        terms = names(dim)
        if not removing and condition[0]=='eq':
            terms += dim.get('values',{}).get(condition[1],[])
        for term in terms:
            aliases.setdefault(term,set()).add(key)
    suffix = _QUALIFIER.search(body)
    if suffix and body not in aliases:
        body = body[:suffix.start()].strip()
    spans = _tokens(body, aliases.items())
    selected = set()
    pos = 0
    error = '操作对象须与上轮已确认的条件逐一对应。'
    for start,end,keys in spans:
        between = body[pos:start]
        require((not between if not pos else _JOIN.fullmatch(between)) and len(keys)==1,error)
        selected.update(keys)
        pos = end
    require(pos==len(body) and selected and len(selected)==len(spans),error)
    if suffix and suffix['number']:
        number=suffix['number'].replace('两','二')
        count=int(number) if number.isdigit() else '零一二三四五六七八九十'.index(number)
        require(len(selected)==count,'列出的条件和声明的数量不一致。')
    return selected


def _operations(text, prev, cat, only_time):
    keep,drop = set(),set()
    exclusive = False
    clauses = re.split(r'([，,；;。？！?!])',text)
    for i in range(0,len(clauses),2):
        clause = clauses[i].strip()
        if (_ROUNDING.search(clause) or _KEEP_GROUPS.fullmatch(clause)
                or re.fullmatch(r'(?:其他条件|其余条件|条件)?(?:不变|照旧)',clause)):
            continue
        cmd = _COMMAND.fullmatch(clause)
        if not cmd:
            continue
        remove = _removal_target(cmd)
        body = remove or cmd['lead'] or cmd['trail']
        # Global resets and first-turn filters belong to the base grammar.
        if remove and (not prev or clause in ('取消全部筛选','清除全部筛选')):
            continue
        require(prev,'没有可供修改的历史条件。')
        targets = _bound_targets(body.strip(),prev,cat,bool(remove))
        only = bool(cmd['only'] or cmd['sole'])
        require(not exclusive and not (only and (keep or drop or only_time)),
                '请明确需要单独保留的筛选范围。')
        if only:
            require(targets-{None},'请明确要单独保留的业务筛选。')
            exclusive = True
        (drop if remove else keep).update(targets)
        clauses[i]='其他条件不变'
    require(not (drop & keep) and not (only_time and drop),'同一轮中的条件操作相互冲突。')
    return ''.join(clauses), _ScopeEdits(frozenset(keep),frozenset(drop),exclusive,only_time)


def _edit_request(q, prev, cat):
    """Bind anaphoric edits to prior typed slots before resolving the next turn.

    An explicit whitelist narrows the inherited filter map. A preservation
    clause only asserts that a prior binding must survive the current turn.
    No edit may mutate a snapshot held for undo.
    """
    only_time = re.match(r'^\s*(?:只|仅)(?:改|换|修改|更换)(?:时间|日期)(?:范围)?\s*[，,；;]\s*', q)
    if only_time:
        require(prev, '没有可修改的历史时间。')
        q = q[only_time.end():]
    target = re.fullmatch(r'\s*(?:改成|换成|改到|改为|换到)\s*(\d{1,2})月份?\s*[。！!]?\s*', q)
    if target and prev and _single_month(prev['period']):
        # A standalone month edit uses the year of the active full month.
        # Bare months, partial dates and questions without a base stay ambiguous.
        q = f"换到{prev['period'][0][:4]}年{target[1]}月"

    if prev and all(_date_bound(t).endswith('-01-01') for t in prev['period']):
        q = re.sub(postfix_filter_removal(r'(?:年份|年度)'), '改为全部历史', q)
    q = re.sub(r'(?:时间|日期)范围(?:别|不要)(?:再)?(?:卡着|限制着|限定着)了?(?=[，,。；;！？?!]|$)',
               '改为全部历史', q)
    return _operations(q,prev,cat,bool(only_time))


def _turn(q,prev,cat,*,restoring=False):
    error=refusal(q,cat)
    if error:raise MetricPlanError(error)
    q=normalize_request(_group_comparison(q,cat),cat)
    q,edits=_edit_request(q,prev,cat)
    only_time=edits.only_time
    require(prev or '其他条件不变' not in q,'没有可继承的完整条件，请补充筛选和时间。')
    precision=_rounding(q)
    require(not re.search(r'各取|各自取|每组|组内|分别取',q),'不支持组内排名。')
    entries=[(name,k) for k,s in cat['metrics'].items() for name in names(s)]
    q=normalize_measures(normalize_hours(q,cat['dimensions'].values()),entries)
    # Classifiers are evidence for an actual count, never for an arbitrary measure.
    if '有几个' in q:
        counts=[re.escape(name) for name,key in entries if cat['metrics'][key]['op'] in ('count','distinct')]
        if counts:
            q=re.sub(r'有几个(?=(?:'+'|'.join(counts)+r')(?:[，,。？?!！]|$))','',q)
    metrics=_tokens(q,entries)
    rewritten=normalize_rank(q,metrics,cat['dimensions'].values(),cat['metrics'])
    if rewritten!=q:
        q=rewritten
        metrics=_tokens(q,entries)
    # Don't let statistical words inside a defined metric look like a date comparison.
    summed=[(a,b) for a,b,key in metrics if cat['metrics'][key]['op']=='sum']
    scoped = blank_measure_units(q,metrics,cat['metrics'])
    inherited=edits.inherit(prev.get('filters',{}))
    filters,text,subtract=_filters(scoped,cat,inherited,summed)
    axes=_axes(text,cat,metrics)
    clock=blank_row_subject(_blank(text,metrics+axes),cat.get('entity'),metrics)
    clock=normalize_year_ranges(clock)
    if precision is not None and len(metrics)>0:
        ops=[cat['metrics'][key]['op'] for _,_,key in metrics]
        if ops.count('avg')==1 and set(ops)<={'sum','count','distinct','avg'}:
            clock=re.sub(r'(?:平均值|均值)(?=\s*保留\s*[\d零一二两三四五六]\s*位小数)',' ',clock)
    period_text=clock.strip()
    month=_month_turn(period_text,False)
    stated,window=_period_parts(period_text,prev.get('period'),month,cat)
    if _ALL_HISTORY.search(clock):
        require(not stated and not month and not _RELATIVE_MONTH.search(clock)
                and not _RECENT_MONTHS.search(clock),'请只指定一个时间范围。')
        stated=window=list(cat['coverage'])
    if window is None:
        window=prev.get('period')
    require(window,'请给出时间范围或明确查询全部历史。')
    begin,end=map(_date_bound,window)
    _check_grain(cat,begin,end)
    require(cat['coverage'][0]<=begin<end<=cat['coverage'][1],
            '请求超出该业务数据的可用期间，请缩小时间范围。')
    # A restore tail is an edit of the selected snapshot. An absolute
    # date replaces its window only, even when it starts a new clause.
    keep=restoring or only_time or not stated or re.search(r'改到|改为|换到|继续|沿用|保持|不变|同一|仍然|仍旧|还是|依然|照旧',q)
    if not keep and prev.get('filters'):
        filters,_,_=_filters(scoped,cat,{},summed)
    else:
        for key in subtract:
            filters[key]=_subtract(inherited[key],filters[key])
    if only_time:
        require(window!=prev['period'] or stated or month,'请指定新的时间范围。')
        require(filters==prev['filters'] and not metrics and not axes and precision is None,
                '仅修改时间时不能同时修改其他字段。')
    edits.check(prev,filters,window)
    direction=_ORDER_DIRECTION.search(clock)
    require(len(_ORDER_DIRECTION.findall(clock))<=1,'一次只能指定一个排序方向。')
    bound=_rank_limit(clock)
    _check_terms(clock,stated,month,window,bound)
    order=None
    if not direction and not bound and re.search(r'排名|排序|排行|最[高低多少]',clock):
        raise MetricPlanError('请明确排序方式或排名数量。')
    if direction or bound:
        require(not only_time,'仅修改时间时不能同时重新排序。')
        rank_text=_RELATIVE_MONTH.sub(lambda match:' '*len(match[0]),clock)
        marker=direction or re.search(r'(?:前|最[高低多少]的?|top)\s*[\d一二两三四五六七八九十]',rank_text,re.I)
        require(marker,'请明确排名依据与数量。')
        stop=marker.start()
        before=[item for item in sorted(metrics+axes) if item[1]<=stop]
        require(before,'排名缺少明确的依据。')
        key=before[-1][2]
        desc=bool(direction['desc']) if direction else True
        if bound:
            require(key in cat['metrics'],'排名须按输出指标排序。')
        order=[key,desc]
    dims=unique(k for _,_,k in axes)
    measures=unique(k for _,_,k in metrics)
    listing=list(re.finditer(r'列出|依次列|返回|给出|输出',q))
    if listing:
        start=listing[-1].end()
        projected=unique(k for a,_,k in metrics if a>=start)
        listed=unique(k for a,_,k in axes if a>=start)
        if projected:
            require(set(projected)==set(measures),'输出列表与统计指标不一致。')
            measures=projected
        if listed:
            require(set(listed)==set(dims),'输出列表与分组维度不一致。')
            dims=listed
    if not measures:
        require(edits.exclusive or edits.drop or clock!=q or
                _RELATIVE_MONTH.search(clock) or _RECENT_MONTHS.search(clock) or
                (month and month['same_year']) or stated or precision is not None,
                '没有可执行的指标或变更。')
        require(prev.get('metrics') and keep,'请明确要查询的已定义指标，不自动替代未知业务概念。')
        measures=list(prev['metrics'])
        if not dims:
            dims=list(prev['dimensions']);order=prev['order'];bound=prev['top']
        if precision is None:precision=prev['precision']
    if _KEEP_GROUPS.search(q):
        require(prev.get('dimensions') and (not dims or dims==prev['dimensions']),'此前没有可沿用的明确分组。')
        dims=list(prev['dimensions'])
    require(len(measures)<=3 and len(dims)<=2,'一次最多三个指标、两个分组。')
    require(not order or dims,'排序和排名需要明确分组维度。')
    require(not bound or dims,'请明确排名维度。')
    return dict(catalog=cat['id'],period=window,filters=filters,metrics=measures,dimensions=dims,
                order=order,top=bound,precision=precision)


_LAST_ACTION = r'(?:(?:上|前)(?:一|1)?(?:轮|次)|刚才|刚刚)'
_RESTORE = re.compile(
    r'^\s*(?:请)?(?:'
    r'(?P<undo>撤销|撤回)' + _LAST_ACTION + r'的?(?:修改|更改|调整)'
    r'|(?:恢复|回到|沿用)(?:' + _LAST_ACTION + r'|上个|最近一次)的?有效的?(?:筛选条件|条件|查询)'
    r')\s*(?=[，,。；;：:！？?!]|$)'
)


def resolve(question,history,cat):
    """Rebuild state only inside the active topic, without cross-request storage."""
    state = {}
    snapshots = []

    def advance(q, previous):
        command = _RESTORE.match(q)
        if not command:
            return _turn(q,previous,cat)
        undo = bool(command['undo'])
        # The failed turn didn't install a state. Undoing that turn returns
        # the last valid one. An ordinary follow-up may never do so implicitly.
        index = -2 if undo and previous else -1
        require(len(snapshots)>=-index,'当前话题没有可恢复的查询条件。')
        anchor = snapshots[index]
        tail = q[command.end():].strip(' ，,。；;：:！？?!')
        if tail:
            require(not _NEW_TOPIC.match(tail) and not _RESTORE.match(tail),
                    '重新开始与恢复条件不能同时使用。')
            result = _turn(tail,anchor,cat,restoring=True)
        else:
            result = anchor
        if index==-2:
            snapshots.pop()
        return result

    for q in _topic_history(question,history)[-32:]:
        try:
            state = advance(q,state)
            if not snapshots or state!=snapshots[-1]:
                snapshots.append(state)
        except MetricPlanError:
            state = {}
    return advance(question,state)


def task(question,history,cat,scope):
    """Use canonical business labels as evidence, never table or column names.

    Present filters and grouping separately, even when the same dimension
    can play either role. The model must still select and return valid IDs.
    """
    labels = {k: d['label'] for k, d in cat['metrics'].items()}
    axes = {k: d['label'] for k, d in cat['dimensions'].items()}
    terms = [labels[k] for k in scope['metrics']] if scope else []
    groups = [axes[k] for k in scope['dimensions']] if scope else []
    return dict(
        current_question=question,
        # A resolved scope already contains inherited conditions. Showing raw
        # prior turns again can resurrect a superseded measure or grouping.
        recent_user_questions=[] if scope else _topic_history(question,history)[-3:],
        confirmed_filters={k:scope[k] for k in ('period','filters')} if scope else None,
        available_metrics=labels,
        dimensions=axes,
        output_terms=terms,
        grouping_terms=groups,
        rules=[
            '本轮已解析的输出词是口径依据。每个输出词对应一个独立字段，按顺序填写 metrics，不能重复、合并或替换。',
            '目录中的标准中文名称和英文 ID 均可使用。保留总量、分项、均值、占比之间的区别。',
            '只有 grouping_terms 才能进入 dimensions。没有分组时写 []。筛选条件只用于选记录。',
            '给齐五个字段。仅输出一个 JSON 对象。指标与分组都能映射时 unsupported 必须是 null。',
            '有明确排名时 sort_by 用指标 ID，top 用整数。其余用 null。无法映射时返回空数组和 unsupported 为 unknown。'
        ],
        format=dict(metrics=['标准名或ID'], dimensions=[], sort_by=None, top=None, unsupported=None)
    )


def _catalog_ids(raw, cat):
    """Resolve exact labels only. Never approximate, expand synonyms or change a field's role."""
    options = {}
    for group in ('metrics', 'dimensions'):
        for key, spec in cat[group].items():
            for term in (key, spec['label']):
                options.setdefault(term, set()).add((group, key))

    def resolve_id(value, group=None):
        if not isinstance(value, str) or value not in options:
            return value  # The existing validator rejects unknown and non-string fields.
        candidates = options[value]
        require(len(candidates) == 1, '目录名称不唯一，请检查绑定。')
        role, key = next(iter(candidates))
        require(group is None or group == role, '指标与维度不可互换。')
        return key

    normalized = raw.copy()
    for group in ('metrics', 'dimensions'):
        if isinstance(raw.get(group), list):
            normalized[group] = [resolve_id(item, group) for item in raw[group]]
    if raw.get('sort_by') is not None:
        normalized['sort_by'] = resolve_id(raw['sort_by'])
    return normalized


def plan(raw,cat,scope):
    require(isinstance(raw,dict) and set(raw)<={'metrics','dimensions','sort_by','top','unsupported'},
            '只能提供受控的指标和维度计划。')
    if raw.get('unsupported') is not None:
        require(raw['unsupported']=='unknown' and not raw.get('metrics') and not raw.get('dimensions')
                and raw.get('sort_by') is None and raw.get('top') is None,
                '不支持的计划不能提供查询字段。')
        return dict(unsupported='unknown')
    require(scope and scope.get('catalog')==cat['id'],'计划缺少匹配的数据源范围。')
    raw = _catalog_ids(raw, cat)
    # Repeat the user's resolved labels on the one permitted repair turn.
    # Never modify a disagreeing plan to make it executable.
    require(all(k in cat[field] for field in ('metrics','dimensions') for k in scope[field]),'范围含未知字段。')
    labels = [cat['metrics'][k]['label'] for k in scope['metrics']]
    groups = [cat['dimensions'][k]['label'] for k in scope['dimensions']]
    hint = f'仅按已确认的中文名称填列。指标为{labels}，分组为{groups}。'
    for field,limit in [('metrics',3),('dimensions',2)]:
        seq=raw.get(field)
        if field=='dimensions' and field not in raw and not scope[field]:
            seq=[]
        require(isinstance(seq,list) and len(seq)<=limit and (field!='metrics' or seq)
                and all(isinstance(x,str) and x in cat[field] for x in seq) and len(seq)==len(set(seq)),
                '需要明确且不重复的目录指标和维度。'+hint)
    n=raw.get('top')
    require(n is None or (type(n) is int and 1<=n<=1000),'排名数量无效。')
    require(raw.get('sort_by') is None or raw['sort_by'] in raw['metrics']+raw.get('dimensions',[]),'排序字段未输出。')
    # The selector must identify the measures and grouping. Reorder only
    # when the same set is present. A disagreement triggers the service's
    # bounded repair turn, never a silent substitution of unrelated fields.
    for field in ('metrics','dimensions'):
        chosen = raw.get(field, [])
        expected = scope[field]
        if set(chosen) != set(expected):
            # Only resolved IDs can appear here. Identify the exact difference
            # without reflecting arbitrary model text or auto-filling the plan.
            extra = [k for k in chosen if k not in expected]
            missing = [k for k in expected if k not in chosen]
            changes = '、'.join(f"{cat[field][k]['label']}（ID {k}）" for k in missing)
            message = f'指标或分组与已确认的用户要求不符。请更正 {field}。'
            if extra:
                message += '移除多选的 ID ' + '、'.join(extra) + '。'
            if missing:
                message += f'漏选了{changes}，请加入对应 ID。'
            # A replacement is not an append. State the target cardinality
            # without repeating unrelated fields or accepting a partial plan.
            message += f'最终 {field} 必须恰好有 {len(expected)} 项。'
            if not set(chosen).intersection(expected):
                message += f'请整体替换 {field} 数组为 {expected}，不得追加原值。'
            elif extra and missing:
                # IDs above describe only the errors. Give the complete
                # ordered projection in trusted labels to preserve overlap.
                targets = labels if field=='metrics' else groups
                message += f'请用标准中文名称重新填写完整的 {field} 数组，按顺序为 {targets}。'
            raise MetricPlanError(message + '保留其余正确字段，并同步更正排序引用。')
    return dict(metrics=scope['metrics'][:],dimensions=scope['dimensions'][:],
                sort_by=scope['order'][0] if scope['order'] else None,top=scope['top'],unsupported=None)


def _expression(spec,day):
    column=exp.column(spec['column'])
    op=spec['op']
    scalar={'sum':exp.Sum,'avg':exp.Avg,'max':exp.Max,'min':exp.Min,'count':exp.Count}
    if op in scalar:
        return scalar[op](this=column)
    if op=='distinct':
        return exp.Count(this=exp.Distinct(expressions=[column]))
    denominator=(exp.Count(this=exp.Distinct(expressions=[exp.column(day)]))
                 if op=='per_day' else exp.Sum(this=exp.column(spec['denominator'])))
    scaled=exp.Mul(this=exp.Literal.number('100.0' if op=='percent' else '1.0'),expression=exp.Sum(this=column))
    return exp.Div(this=scaled,typed=True,expression=exp.Nullif(this=denominator,expression=exp.Literal.number(0)))


def _predicate(d,condition):
    require(isinstance(condition,list) and len(condition) in (2,3))
    op,*values=condition
    column=exp.column(d['column'])
    if 'values' in d:
        if op in ('in','not_in'):
            require(len(values)==1 and isinstance(values[0],list))
            members=values[0]
            require(2<=len(members)<=len(d['values'])
                    and all(isinstance(value,str) and value in d['values'] for value in members)
                    and len(set(members))==len(members),'筛选集合包含重复或未知值。')
            inside=exp.In(this=column,expressions=[exp.Literal.string(v) for v in members])
            return exp.Not(this=inside) if op=='not_in' else inside
        require(op in ('eq','ne') and len(values)==1 and isinstance(values[0],str) and values[0] in d['values'])
        lit=exp.Literal.string(values[0])
        return column.eq(lit) if op=='eq' else column.neq(lit)
    require('range' in d and all(type(n) is int for n in values))
    require((op=='eq' and len(values)==1) or (op=='between' and len(values)==2))
    require(d['range'][0]<=values[0]<=values[-1]<=d['range'][1])
    if op=='eq':
        return column.eq(exp.Literal.number(values[0]))
    return exp.Between(this=column,low=exp.Literal.number(values[0]),high=exp.Literal.number(values[1]))


def compile_query(p,scope,cat):
    if p.get('unsupported')=='unknown':
        return {'success':False,'message':'请提供业务目录支持的指标和维度。'}
    validate(cat)
    require(plan(p,cat,scope)==p,'计划与已确认的口径不一致。')
    dims,measures=p['dimensions'],p['metrics']
    require(isinstance(scope['period'],list) and len(scope['period'])==2)
    begin,end=map(_date_bound,scope['period'])
    _check_grain(cat,begin,end)
    require(cat['coverage'][0]<=begin<end<=cat['coverage'][1])
    for date in (begin,end):
        try:
            require(dt.date.fromisoformat(date).isoformat()==date)
        except ValueError as error:
            raise MetricPlanError('范围内含无效日期。') from error
    places=scope['precision']
    require(places is None or (type(places) is int and 0<=places<=6))
    columns={k:exp.column(cat['dimensions'][k]['column']) for k in dims}
    expressions={k:_expression(cat['metrics'][k],cat['date']) for k in measures}
    fields=[col.as_(key) for key,col in columns.items()]
    for key,value in expressions.items():
        if places is not None:
            value=exp.Round(this=exp.cast(value.copy(),'DECIMAL'),decimals=exp.Literal.number(places))
        fields.append(value.as_(key))
    source=exp.Table(this=exp.to_identifier(cat['table']),db=exp.to_identifier(cat['schema']))
    day=exp.column(cat['date'])
    query=exp.select(*fields).from_(source).where(day>=exp.Literal.string(begin),day<exp.Literal.string(end))
    for key,condition in scope['filters'].items():
        require(key in cat['dimensions'])
        query=query.where(_predicate(cat['dimensions'][key],condition))
    if columns:
        query=query.group_by(*columns.values())
    sort=[]
    if scope['order']:
        key,desc=scope['order']
        require(type(desc) is bool and key in {**columns,**expressions} and columns)
        sort.append(exp.Ordered(this={**columns,**expressions}[key].copy(),desc=desc,nulls_first=False))
    if p['top'] is not None:
        require(sort and p['sort_by'] in measures)
    sort.extend(exp.Ordered(this=col.copy(),desc=False,nulls_first=False)
                for key,col in columns.items() if key!=p['sort_by'])
    if sort:
        query=query.order_by(*sort)
    sql=query.limit(p['top'] or 1001).sql(dialect='postgres')
    return {'sql':sql,'tables':[cat['table']],'success':True,'chart-type':'table',
            'brief':'经营指标查询','result_columns':[{'id':k,'export_name':k} for k in dims+measures]}
