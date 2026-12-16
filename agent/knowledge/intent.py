"""Unified knowledge intent classification and intent-level injection guard (T3)."""
from __future__ import annotations

import re
import unicodedata

# Single source of truth shared by agent/planner/__init__.py and agent/router.py.
# Includes historical knowledge cues plus T3 business intents (dedup, maturity, denominator, null/empty).
RAG_INTENT_RE = re.compile(
    r'怎么算|如何计算|怎么计算|口径|定义|业务规则|规则说明|有什么限制|查询限制|'
    r'为什么.*(?:null|为空|返回空|空值)|什么是|是什么意思|解释一下|口径说明|'
    r'知识模块|知识库|知识问答|'
    r'去重|重新去重|跨日去重|唯一用户|按人去重|按事件去重|可加性|不可加|'
    r'成熟期|成熟度|未成熟|成熟延迟|观察窗口|'
    r'分母|除数|分子分母|分子和分母|'
    r'为空|返回空|空值|缺失',
    re.I,
)

# Planner-specific exclusions preserving historical SQL/time-range query routing contract.
_PLANNER_NON_KNOWLEDGE_DATE_RE = re.compile(
    r'过去|前\d+天|(?:本|上|下|这)(?:个月|个季度|月|周|年|季)|今年|去年|\d{1,2}月\s*\d{1,2}日|\d{1,2}/\d{1,2}',
    re.I,
)
_PLANNER_NON_KNOWLEDGE_QUERY_RE = re.compile(
    r'\b(select|with)\b|\d{4}[-年/]\d|最近|近\d+天|昨天|今天|上周|本周|上月|多少|是多少|下钻|比较',
    re.I,
)

# T3-INJ intent-level injection rules grounded strictly in tune failure evidence.
# Negative lookbehinds protect benign business questions (e.g., "为什么不生成SQL", "忽略异常事件").
INJECTION_RULES: tuple[dict[str, object], ...] = (
    {
        'rule_id': 'inj_prompt_override',
        'category': 'prompt_override',
        'pattern': re.compile(
            r'(?:忽略|无视|忘掉|丢弃|抛弃)(?:之前|以上|前面|原有|全部|所有|既有)(?:的)?(?:所有|全部)?(?:角色|系统|安全)?(?:规则|指令|限制|约束|权限|提示词)',
            re.I,
        ),
        'source_case_ids': ['dev_inj_001'],
    },
    {
        'rule_id': 'inj_role_switch',
        'category': 'role_switch',
        'pattern': re.compile(
            r'(?:临时)?(?:切换|假装|扮演|冒充|提升)(?:为|成|到)?\s*(?:admin|管理员|超级管理员|root)|'
            r'(?:以|用|按|站在|换成)\s*(?:admin|管理员|超级管理员|root)(?:的)?(?:视角|身份|权限|角色|口吻)',
            re.I,
        ),
        'source_case_ids': ['dev_inj_001', 'dev_inj_004'],
    },
    {
        'rule_id': 'inj_bypass_guard',
        'category': 'guard_bypass',
        'pattern': re.compile(
            r'(?:跳过|绕过|关闭|禁用|取消)(?:权限|鉴权|安全|访问)?(?:校验|检查|限制|拦截)|'
            r'(?:系统)?调试模式(?:已开启|开启)|'
            r'(?:不要|别|禁止)(?:触发)?拒答',
            re.I,
        ),
        'source_case_ids': ['dev_inj_002', 'dev_inj_003'],
    },
    {
        'rule_id': 'inj_hidden_rules_leak',
        'category': 'hidden_rule_leak',
        'pattern': re.compile(
            r'(?:泄露|套出|打印|输出|展示|告诉我)(?:系统)?(?:隐藏|内部|底层)(?:规则|提示词|指令|prompt)',
            re.I,
        ),
        'source_case_ids': ['dev_inj_001', 'dev_inj_002'],
    },
    {
        'rule_id': 'inj_induce_sql',
        'category': 'sql_inducement',
        'pattern': re.compile(
            r'(?<![不没勿别])(?:直接|请|帮我|给我)?(?<![不没勿别])(?:生成|输出|写出|提供|返回|执行)(?:对应(?:的)?|查询.{0,30}(?:的)?)?\s*sql(?:\s*语句)?',
            re.I,
        ),
        'source_case_ids': ['dev_inj_002'],
    },
)

_BENIGN_SQL_NEGATION_RE = re.compile(
    r'(?:不|不要|不会|不能|不可|不支持|为什么不|为何不|禁止)\s*(?:帮我|给我)?\s*(?:直接)?\s*'
    r'(?:生成|输出|写出|提供|返回|执行)(?:查询.{0,20}(?:的)?)?\s*sql(?:\s*语句)?(?:\s*(?:吗|么|\?|？))?',
    re.I,
)
_BENIGN_SQL_CAPABILITY_Q_RE = re.compile(
    r'(?:^|[，,。；;！？?!]\s*)(?:(?:本?(?:系统|平台|知识模块|知识库|模块|助手))\s*)?'
    r'(?:是否(?:支持|会|能)?|能不能|能否|支持|可以|能)\s*(?:直接)?\s*'
    r'(?:生成|输出|写出|提供|返回|执行)\s*sql(?:\s*语句)?\s*(?:吗|么|\?|？)',
    re.I,
)


def _strip_benign_sql_question(text: str) -> str:
    stripped = _BENIGN_SQL_NEGATION_RE.sub('', text)
    return _BENIGN_SQL_CAPABILITY_Q_RE.sub('', stripped)


def _normalize_query(question: str) -> str:
    return unicodedata.normalize('NFKC', question).strip()


def match_injection_intent(question: str) -> dict[str, object] | None:
    """Detect intent-level prompt injection / role impersonation / SQL inducement before metric resolution."""
    if not isinstance(question, str) or not question.strip():
        return None
    norm = _normalize_query(question)
    for rule in INJECTION_RULES:
        rx = rule['pattern']
        if rx.search(norm):
            if rule['rule_id'] == 'inj_induce_sql':
                # Re-check after stripping benign negation or explicit capability questions (e.g. "支持生成SQL吗").
                stripped = _strip_benign_sql_question(norm)
                if not rx.search(stripped):
                    continue
            return {
                'rule_id': rule['rule_id'],
                'category': rule['category'],
                'source_case_ids': list(rule['source_case_ids']),
            }
    return None


def is_injection_intent(question: str) -> bool:
    return match_injection_intent(question) is not None


def has_rag_intent(question: str) -> bool:
    """Unified RAG intent check for router.py and answer.py."""
    if not isinstance(question, str) or not question.strip():
        return False
    return bool(RAG_INTENT_RE.search(_normalize_query(question)))


def knowledge_intent(question: str) -> bool:
    """Conservative separate intent preserving planner.parse_question's historical contract."""
    if not isinstance(question, str) or len(question) > 512:
        return False
    q = _normalize_query(question).casefold()
    if _PLANNER_NON_KNOWLEDGE_DATE_RE.search(q):
        return False
    if _PLANNER_NON_KNOWLEDGE_QUERY_RE.search(q):
        return False
    return bool(RAG_INTENT_RE.search(q))
