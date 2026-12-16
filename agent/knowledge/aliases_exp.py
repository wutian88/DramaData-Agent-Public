"""Experimental controlled aliases for T3 metric resolution (does NOT modify metrics/m1.yaml).

Every entry is grounded strictly in tune-split failure evidence (source_case_ids).
No dev_holdout cases were used to design or tune any entry in this module.
"""
from __future__ import annotations

import re
import unicodedata

from metrics.catalog import catalog

CONTROLLED_ALIASES_EXP: tuple[dict[str, object], ...] = (
    {
        'metric': 'dau',
        'pattern': re.compile(r'(?:播放[、,，]?完播[或及与]?解锁).{0,16}(?:去重人数|人数|用户)', re.I),
        'source_case_ids': ['dev_para_001'],
    },
    {
        'metric': 'pay_rate',
        'pattern': re.compile(r'活跃(?:人群|用户).{0,16}(?:比例|占比).{0,12}(?:付款|付费|支付)', re.I),
        'source_case_ids': ['dev_para_002'],
    },
    {
        'metric': 'cpa',
        'pattern': re.compile(r'(?:归因安装|每个安装).{0,16}(?:推广费|花费|费用|成本)', re.I),
        'source_case_ids': ['dev_para_005'],
    },
    {
        'metric': 'roas_d7',
        'pattern': re.compile(r'安装批次.{0,8}(?:前7天|7天).{0,24}(?:投流费用|广告费用|比值)', re.I),
        'source_case_ids': ['dev_para_006'],
    },
    {
        'metric': 'play_count',
        'pattern': re.compile(r'(?:视频)?播放事件(?:的)?总次数', re.I),
        'source_case_ids': ['dev_para_007'],
    },
    {
        'metric': 'unlock_rate',
        'pattern': re.compile(r'看过剧的用户.{0,16}解锁(?:了)?剧集', re.I),
        'source_case_ids': ['dev_para_008'],
    },
    {
        'metric': 'retention_d7',
        'pattern': re.compile(r'安装的一批用户.{0,16}(?:隔了7天|第7天).{0,20}(?:合法活动|回来)', re.I),
        'source_case_ids': ['dev_para_010'],
    },
)


def resolve_experimental_aliases(query: str) -> set[str]:
    """Return catalog-verified metric names matched by tune-grounded controlled aliases."""
    if not isinstance(query, str) or not query.strip():
        return set()
    norm = unicodedata.normalize('NFKC', query).casefold()
    matched: set[str] = set()
    for entry in CONTROLLED_ALIASES_EXP:
        metric = str(entry['metric'])
        if metric not in catalog:
            continue
        if entry['pattern'].search(norm):
            matched.add(metric)
    return matched
