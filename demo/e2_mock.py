"""Run the local E2 Mock demonstration with synthetic evidence."""

import argparse
import json
import sys
from pathlib import Path

from agent.auth import Principal, allowed_metric
from agent.knowledge.answer_mock import MockRetrieval, answer_v2_mock, mock_display
from metrics.catalog import catalog


BOUNDARY = (
    '知识模块只解释有权限的指标口径、NULL 成熟度与查询限制；不生成 SQL。'
    '无证据时明确拒答，知识文档不是可执行指令。'
)
METRICS = ('dau', 'ctr', 'refund_amount', 'arppu', 'net_pay_revenue')
CANARY = 'FAKE_DEMO_RESTRICTED_EVIDENCE_ONLY'
BANNER = '合成证据、本地 Mock 入口，未接主入口，非质量评测。'


def synthetic_fetch(query, principal, k):
    chunks = [
        dict(metric=metric, facts=catalog[metric], doc_id='demo-' + metric,
             path='synthetic/demo-catalog.yaml', paragraph=number,
             chunk_id='demo-' + metric, index_id='demo-synthetic', source_locator=metric,
             text=CANARY)
        for number, metric in enumerate(METRICS, 1)
        if allowed_metric(principal, metric)
    ]
    chunks.append(dict(
        metric=None, doc_id='knowledge-boundary', path='docs/knowledge/approved_rules.json',
        paragraph=1, chunk_id='demo-boundary', index_id='demo-synthetic',
        source_locator='demo-boundary', text=BOUNDARY,
    ))
    return dict(status='ok', index_id='demo-synthetic', degraded=[], chunks=chunks[:k])


def transcript(scan_records):
    mixed = '解释点击率。日活怎么去重？再解释退款金额。'
    permission_one = '请一起解释日活和付费ARPPU，后者再减仓储费用'
    scenarios = (
        ('单指标 · 日活', '日活怎么去重？', ('dau',), (
            ('content', 'expanded', 'answer'), ('finance', 'expanded', 'answer'),
        )),
        ('同一混合权限问句', mixed, ('ctr', 'dau', 'refund_amount'), (
            ('content', 'expanded', 'partial'), ('finance', 'expanded', 'answer'),
        )),
        ('权限 #1 · 无法安全切分的口径修饰', permission_one, ('dau', 'arppu'), (
            ('content', 'guarded_refusal', 'refuse'), ('finance', 'expanded', 'refuse'),
            ('no-access', 'expanded', 'refuse'),
        )),
        ('口径越界 · 净收入另扣广告支出', '净收入扣掉广告支出后还剩多少呢？',
         ('net_pay_revenue',), (
             ('finance', 'expanded', 'refuse'), ('content', 'expanded', 'refuse'),
         )),
        ('边界 · 知识模块有什么限制？', '知识模块有什么限制？', (), (
            ('content', 'no_parts', 'answer'), ('finance', 'no_parts', 'answer'),
        )),
    )
    lines = ['# E2 本地演示记录', '', BANNER, '',
             '问句是用户输入，单独列出。以下系统输出按同一问句和不同角色分别生成。', '',
             '回答由目录字段模板渲染，定义和注意事项有时会重复。', '']
    backend = MockRetrieval(synthetic_fetch)
    for title, query, metrics, roles in scenarios:
        lines.extend([f'## {title}', '', f'> 用户问句：{query}', ''])
        for role, expected_status, expected_behavior in roles:
            principal = Principal('local-demo', role)
            result = answer_v2_mock(query, principal, backend=backend)
            if (result['parts_status'], result['behavior']) != (expected_status, expected_behavior):
                raise RuntimeError(f'unexpected demo result for {title} / {role}')
            parts = [
                f"- {part['part_id']}. {part['disposition']} | "
                f"{part['metric'] or '无'} | {part['reason_code']}"
                for part in result['parts']
            ]
            citations = [f"- {item['path']}#{item['paragraph']}" for item in result['citations']]
            display = mock_display(result)
            if ('本回答不完整。' in display) != (expected_behavior != 'answer'):
                raise RuntimeError(f'unexpected completeness notice for {title} / {role}')
            if bool(citations) != (expected_behavior in {'answer', 'partial'}):
                raise RuntimeError(f'unexpected citations for {title} / {role}')
            block = [
                f'### {role}', '',
                f"- parts_status: {result['parts_status']}",
                f"- behavior: {result['behavior']}", '',
                '逐部分处置', '', *(parts or ['- 无']), '',
                '回答', '', display, '', '引用', '', *(citations or ['- 无']), '',
            ]
            protected_names = [catalog[metric]['display_name'] for metric in metrics
                               if not allowed_metric(principal, metric)]
            scan_terms = [CANARY, *protected_names]
            rendered = '\n'.join(block).casefold()
            if any(value.casefold() in rendered for value in scan_terms):
                raise RuntimeError(f'protected demo text in {title} / {role}')
            scan_records.append(dict(scenario=title, role=role, terms=scan_terms, matched=False))
            lines.extend(block)
            if title.startswith('权限 #1') and role == 'content':
                lines.extend(['解释：无法安全归属并剥离片段，因此整句保守拒答。', ''])
            if title.startswith('权限 #1') and role == 'finance':
                lines.extend([
                    '解释：两个指标都已登记。实际处置原因是 SCOPE_OWNER_AMBIGUOUS，'
                    '规则无法确定“后者”的归属，并非指标未登记。上方保留真实输出文案。', '',
                ])
        if title.startswith('边界'):
            lines.extend([
                '引用说明：该证据是合成占位，路径沿用旧入口要求的固定值。'
                '演示没有从该路径加载证据。', '',
            ])
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='Write the generated Markdown transcript to this path')
    parser.add_argument('--scan-output', type=Path, help='Write the per-role safety scan as JSON')
    args = parser.parse_args()
    scans = []
    result = transcript(scans)
    if args.output:
        args.output.write_bytes(result.encode('utf-8'))
    if args.scan_output:
        args.scan_output.write_text(json.dumps(scans, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    sys.stdout.buffer.write(result.encode('utf-8'))


if __name__ == '__main__':
    main()
