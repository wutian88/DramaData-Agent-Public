"""Conservative checks for explicit changes to a registered metric definition."""
import re
import unicodedata


_NUM = r'[0-9]+|[零〇一二两三四五六七八九十百]+'
_WINDOW = re.compile(rf'(第)?\s*({_NUM})\s*(天|日|周|个月|月|年)')
_D_WINDOW = re.compile(r'(?<![a-z0-9_])(?:d\s*([0-9]+)|([0-9]+)\s*d)(?![a-z0-9_])', re.I)
_COHORT_ANCHOR = re.compile(r'安装|装机|装好|cohort', re.I)
_WINDOW_CONTEXT = re.compile(
    r'累计|连续|窗口|截止|改成|改为|换成|换为|扩展|延长|缩短|拉长|观察|滚动|跨|回本|回收|留存|周期',
    re.I,
)
_EXPLICIT_WINDOW_CHANGE = re.compile(
    r'窗口|改成|改为|换成|换为|扩展|延长|缩短|拉长|滚动|连续|累计|跨',
    re.I,
)
_DATE = re.compile(r'(?<!\d)\d{4}(?:/\d{1,2}/\d{1,2}(?!\d)|年\d{1,2}月\d{1,2}日)')
_REPORT_RANGE = re.compile(r'(?:最近|过去|近)\s*$')
_INSTALL_DATE_FILTER = re.compile(r'安装日期\s*(?:筛选|过滤|范围为)\s*(?:最近|过去|近)\s*$')
_AFTER_INSTALL = re.compile(r'(?:(?:安装|装机)(?:完成)?|装好)(?:之|以)?后')
_EXPLICIT_FORMULA = re.compile(
    r'除以|[／/]|占[^，。；？！,;!?]{1,48}(?:比例|百分比|占比)|'
    r'(?:以|用|拿|按)[^，。；？！,;!?、]{1,32}?(?:为|作(?:为)?|做|当(?:做|作)?|充当)分[子母]|'
    r'(?:把|将)?分[子母](?:改成|改为|换成|换为|改用|设为|定为|用|按)[^，。；？！,;!?、]{1,32}|'
    r'每(?:次|个|笔|千次)[^，。；？！,;!?]{0,20}(?:平均|花费|成本|多少钱)|'
    r'(?:分摊|摊到|摊给)[^，。；？！,;!?]{0,24}'
)
_COST_ITEM = (
    r'(?:成本|费用|开销|支出|手续费|通道费|渠道费|服务费|税费|分成|佣金|补贴|返点|折扣|优惠券|坏账|折旧|税款|税)'
)
_COST_CHANGE = re.compile(
    rf'(?:(?:扣除|扣掉|扣完|扣减|减去|扣|再减|剔除|刨除|去掉|加上|计入|算上|算入|纳入|包含|叠加|合并)'
    rf'([^，。；？！,;!?]{{1,36}}?{_COST_ITEM}'
    rf'(?:(?:和|与|及)[^，。；？！,;!?]{{1,15}}?{_COST_ITEM})?)'
    rf'|(?:把|将)([^，。；？！,;!?]{{1,36}}?{_COST_ITEM}'
    rf'(?:(?:和|与|及)[^，。；？！,;!?]{{1,15}}?{_COST_ITEM})?)'
    rf'(?:扣除|扣掉|扣完|扣减|减去|剔除|刨除|去掉|加上|计入|算上|算进去|算入|纳入|叠加|合并))'
)
_EXCLUDED_ALIAS = re.compile(r'(?:不(?:是|要|用)问|不讨论|排除)[^，。；？！,;!?]+')
_FORMULA_COMPONENT = re.compile(
    r'(?:以|用|拿|按)([^，。；？！,;!?、]{1,32}?)(?:为|作(?:为)?|做|当(?:做|作)?|充当)分([子母])'
)
_FORMULA_REWRITE = re.compile(
    r'(?:把|将)?分([子母])(?:改成|改为|换成|换为|改用|设为|定为|用|按)([^，。；？！,;!?、]{1,32})'
)
_RATIO_WORDING = re.compile(r'占([^，。；？！,;!?、]{1,48}?)(?:的比例|的百分比|的占比|比例|百分比|占比)')
_CLAUSE_BREAK = re.compile(r'[，。；？！,.;!?：:\n]')
_METRIC_REFERENCE = re.compile(r'^\s*(?:它|该指标|这个指标|这一指标|这个口径|该口径)')
# The ad_spend definition names 投放计划日期消耗; cohort returns name 投流消耗.
_SPEND_WORDING = ('投放费用', '投放成本', '投放支出', '广告消耗')
_REGISTERED_SPEND = ('投流消耗', '投放计划日期消耗')
_SPEND_QUALIFIER = re.compile(r'^(?:历史|实际|已发生)(?:的)?')
_BOUNDARY_ANCHOR = re.compile(r'知识库|知识模块|知识问答')
_BOUNDARY_INTENT = re.compile(
    r'限制|边界|范围|权限|职责|定位|能力|功能|用途|'
    r'(?:能|可以|支持|会|是否|能不能|可不可以|会不会|帮我|用来)'
    r'[^，。；？！,;!?]{0,12}(?:做|干|回答|查询|查|支持|生成|写|跑|执行|提供|解释|处理)|'
    r'生成\s*sql|写\s*sql|跑\s*sql|执行\s*sql|\bsql\b|无证据|拒答|实时数据|查数据|查数',
    re.I,
)


def boundary_request(query):
    text = unicodedata.normalize('NFKC', query).strip()
    return _BOUNDARY_ANCHOR.search(text) is not None and _BOUNDARY_INTENT.search(text) is not None


def _compact(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text).casefold()).replace('除以', '/')


def _number(value):
    if value.isascii() and value.isdigit():
        return int(value)
    digits = {c: i for i, c in enumerate('零一二三四五六七八九')}
    digits.update({'〇': 0, '两': 2})
    if all(c in digits for c in value):
        return int(''.join(str(digits[c]) for c in value))
    total = digit = 0
    for char in value:
        if char in digits:
            digit = digits[char]
        else:
            total += (digit or 1) * {'十': 10, '百': 100}[char]
            digit = 0
    return total + digit


def _window_matches(match, cohort, metric, context=''):
    window = metric.get('observation_window')
    if window is None:
        return not cohort and _EXPLICIT_WINDOW_CHANGE.search(context) is None
    strategy = metric.get('strategy', {})
    order, amount, unit = match.groups()
    ordinal = strategy.get('day', window - 1)
    expected = ordinal if order or strategy.get('kind') == 'retention' else window
    duration = _number(amount) * (7 if unit == '周' else 1)
    return unit in ('天', '日', '周') and duration == expected


def _metric_label_spans(query, metrics):
    for name, metric in metrics.items():
        for label in (name, metric['display_name'], *metric['synonyms']):
            normalized_label = unicodedata.normalize('NFKC', label).casefold()
            yield from (match.span() for match in re.finditer(re.escape(normalized_label), query))


def _windows_supported(query, metrics, matching_metrics):
    labels = tuple(_metric_label_spans(query, metrics))
    for match in _D_WINDOW.finditer(query):
        start, end = match.span()
        if any(left <= start and end <= right for left, right in labels):
            continue
        owner = _scope_owner(query, start, metrics, matching_metrics)
        if owner is None:
            return False
        metric = metrics[owner]
        window = metric.get('observation_window')
        if window is None:
            return False
        amount = int(match.group(1) or match.group(2))
        strategy = metric.get('strategy', {})
        expected = strategy.get('day', window) if strategy.get('kind') == 'retention' else window
        if amount != expected:
            return False
    for match in _WINDOW.finditer(query):
        start, end = match.span(2)[0], match.end()
        if any(left <= start and end <= right for left, right in labels):
            continue  # A duration inside a metric name is not a separate window request.
        clauses = _CLAUSE_BREAK.split(query[:match.start()])
        prefix = clauses[-1]
        suffix = _CLAUSE_BREAK.split(query[match.end():], maxsplit=1)[0]
        context = query if len(metrics) == 1 else prefix + match.group() + suffix
        if len(clauses) > 1 and not prefix.strip() and _AFTER_INSTALL.search(clauses[-2]):
            # A bare duration after an installation clause still requests a window.
            context = clauses[-2] + context
        cohort = _COHORT_ANCHOR.search(context) is not None
        if not (cohort or _WINDOW_CONTEXT.search(context)):
            continue
        if _INSTALL_DATE_FILTER.search(prefix):
            continue
        owner = _scope_owner(query, match.start(), metrics, matching_metrics)
        if owner is None:
            return False
        metric = metrics[owner]
        if (_REPORT_RANGE.search(prefix) and not _AFTER_INSTALL.search(context)
                and (not cohort or metric.get('observation_window') is not None)):
            continue
        if not _window_matches(match, cohort, metric, context):
            return False
    return True


def _registered_formula(definition):
    if '/' not in definition:
        return None
    # A suffix after the denominator explains units or constraints.
    head = re.split(r'[；;，,]', definition, maxsplit=1)[0]
    numerator, separator, denominator = head.rpartition('/')
    if not separator or not numerator or not denominator:
        return None
    return numerator + '/' + denominator


def _formula_text(text):
    # The CTR catalog expresses the two counts as SQL aggregates.
    return (_compact(text).replace('投放sum(clicks)', '点击数')
            .replace('sum(clicks)', '点击数').replace('sum(impressions)', '曝光数'))


def _formula_matches(query, expression, formula):
    if not formula:
        return False
    prefix = _formula_text(query[:expression.start()])
    numerator, _, denominator = formula.partition('/')
    component = _FORMULA_COMPONENT.fullmatch(expression.group())
    if component:
        value, side = component.groups()
        return _formula_text(value) == (numerator if side == '子' else denominator)
    rewrite = _FORMULA_REWRITE.fullmatch(expression.group())
    if rewrite:
        side, value = rewrite.groups()
        return _formula_text(value) == (numerator if side == '子' else denominator)
    ratio = _RATIO_WORDING.fullmatch(expression.group())
    if ratio:
        return _formula_text(ratio.group(1)) == denominator and prefix.endswith(numerator)
    return any(match.start() <= len(prefix) < match.end()
               for match in re.finditer(re.escape(formula), _formula_text(query)))


def _cost_matches(term, definition):
    spend_term = _SPEND_QUALIFIER.sub('', term)
    return term in definition or (
        spend_term in (*_SPEND_WORDING, *_REGISTERED_SPEND)
        and any(registered in definition for registered in _REGISTERED_SPEND)
    )


def _scope_owner(query, start, metrics, matching_metrics):
    clauses = _CLAUSE_BREAK.split(query[:start])
    clause = clauses[-1]
    mentions = matching_metrics(clause)
    if _METRIC_REFERENCE.match(clause):
        # An explicit reference can only inherit a single metric from the adjacent clause.
        if mentions or len(clauses) < 2:
            return None
        mentions = matching_metrics(clauses[-2])
    elif len(metrics) == 1:
        return next(iter(metrics))
    owner = next(iter(mentions)) if len(mentions) == 1 else None
    return owner if owner in metrics else None


def supported_scope(query, metrics, matching_metrics):
    """Require catalog support for recognized derivation cues; aliases alone are insufficient."""
    if _EXCLUDED_ALIAS.search(query):
        return False
    normalized = _DATE.sub('日期', unicodedata.normalize('NFKC', query).casefold())
    if not _windows_supported(normalized, metrics, matching_metrics):
        return False
    definitions = {key: _compact(metric['definition']) for key, metric in metrics.items()}
    for expression in _EXPLICIT_FORMULA.finditer(normalized):
        owner = _scope_owner(normalized, expression.start(), definitions, matching_metrics)
        if owner is None:
            return False
        formula = _registered_formula(_formula_text(definitions[owner]))
        if not _formula_matches(normalized, expression, formula):
            return False
    for cost in _COST_CHANGE.finditer(normalized):
        owner = _scope_owner(normalized, cost.start(), definitions, matching_metrics)
        term = cost.group(1) or cost.group(2)
        if owner is None or not _cost_matches(_compact(term), definitions[owner]):
            return False
    return True
