"""Offline regression checks for live SQL clarification prompt rules."""
from __future__ import annotations

import json

from agent.auth import Principal
from agent.live_sql import build_live_prompt


def test_build_live_prompt_omits_recent_days_and_enforces_clarify_on_vague_dates():
    prompt, _ = build_live_prompt(
        '帮我看看最近整体付费转化情况如何，按安装渠道对比一下。',
        Principal('u-admin', 'admin'),
        '2026-01-14',
        retrieval_docs=[],
    )
    ctx = json.loads(prompt.split('\nCONTEXT ', 1)[1])
    assert 'recent_days' not in ctx
    assert 'NEVER guess or default dates for vague/missing time' in prompt
    assert 'return behavior="clarify"' in prompt


def test_build_live_prompt_clarify_covers_ambiguous_multi_metric_and_filters_without_blocking_answer():
    prompt, _ = build_live_prompt(
        '信息流渠道的买量花费和整体回报到底好不好？',
        Principal('u-ads', 'ads'),
        '2026-01-14',
        retrieval_docs=[],
    )
    assert 'missing/ambiguous visible metrics' in prompt
    assert 'multiple metrics at once' in prompt
    assert 'single-value filters (grouping via dimension is supported)' in prompt
    assert 'Do NOT clarify or refuse if the user asks for a single clearly identifiable visible metric with resolvable dates.' in prompt
    assert 'NEVER clarify or substitute a different visible metric.' in prompt
