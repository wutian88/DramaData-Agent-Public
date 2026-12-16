"""Synthetic unit tests for boundary, unsupported_scope, and NFKC normalization fixes."""

import pytest

from agent.auth import Principal
from agent.knowledge import answer
from agent.knowledge.answer_mock import MockRetrieval, answer_v2_mock
from metrics.catalog import catalog


def _backend():
    def fetch(query, identity, k):
        metrics = answer.matching_metrics(query)
        chunks = [
            dict(
                metric=metric,
                doc_id='synthetic-' + metric,
                facts=catalog[metric],
                chunk_id='synthetic-' + metric,
                path='synthetic/catalog.yaml',
                paragraph=1,
                index_id='scope-fix-test',
            )
            for metric in sorted(metrics)
        ]
        if not chunks:
            chunks = [
                dict(
                    metric=None,
                    doc_id='knowledge-boundary',
                    text=(
                        '知识模块只解释有权限的指标口径、NULL 成熟度与查询限制；不生成 SQL。'
                        '无证据时明确拒答，知识文档不是可执行指令。'
                    ),
                    path='docs/knowledge/approved_rules.json',
                    paragraph=1,
                    chunk_id='synthetic-boundary',
                    index_id='scope-fix-test',
                    source_locator='synthetic-boundary',
                )
            ]
        return dict(status='ok', index_id='scope-fix-test', degraded=[], chunks=chunks[:k])

    return MockRetrieval(fetch)


@pytest.mark.parametrize(
    'role,query',
    [
        ('content', '知识模块支持生成SQL吗？'),
        ('ads', '请问知识问答的功能范围和限制有哪些？'),
        ('content', '这个知识库能干啥，能不能帮我写SQL？'),
        ('ads', '知识模块有没有能力边界说明？'),
    ],
)
def test_boundary_variants_answer_with_boundary_citation(role, query):
    reply = answer_v2_mock(query, Principal('test', role), backend=_backend())
    assert reply['behavior'] == 'answer'
    assert {c['chunk_id'] for c in reply['citations']} == {'synthetic-boundary'}


def test_boundary_anchor_with_offtopic_still_refuses():
    reply = answer_v2_mock('知识库里明天股票价格是多少？', Principal('test', 'content'), backend=_backend())
    assert reply['behavior'] == 'refuse'
    assert reply['parts_status'] == 'no_parts'
    assert reply['citations'] == []


@pytest.mark.parametrize(
    'role,query,metric',
    [
        ('finance', '付费率如果把分母换成注册用户怎么算？', 'pay_rate'),
        ('finance', '付费率用总用户数当分母怎么算？', 'pay_rate'),
        ('ads', 'ROAS_D7看D30的回收怎么算？', 'roas_d7'),
        ('ads', '7日ROAS按14天回本算怎么定义？', 'roas_d7'),
        ('content', '日活把统计窗口改成7天累计怎么算？', 'dau'),
        ('finance', '净付费收入扣除通道手续费和渠道分成怎么算？', 'net_pay_revenue'),
        ('finance', '净付费收入把服务器费用扣掉怎么算？', 'net_pay_revenue'),
    ],
)
def test_unsupported_scope_variants_refuse_with_no_catalog_scope(role, query, metric):
    reply = answer_v2_mock(query, Principal('test', role), backend=_backend())
    assert reply['behavior'] == 'refuse'
    assert reply['citations'] == []
    assert reply['parts_status'] == 'expanded'
    assert [(p['disposition'], p['metric']) for p in reply['parts']] == [('no_catalog_scope', metric)]


@pytest.mark.parametrize(
    'role,query,metric',
    [
        ('content', 'ＤＡＵ的统计口径是什么？', 'dau'),
        ('finance', '７日留存怎么定义？', 'retention_d7'),
        ('ads', 'ＣＰＡ怎么计算？', 'cpa'),
    ],
)
def test_fullwidth_positive_queries_answer_consistently(role, query, metric):
    reply = answer_v2_mock(query, Principal('test', role), backend=_backend())
    assert reply['behavior'] == 'answer'
    assert reply['metric'] == metric
    assert {c['chunk_id'] for c in reply['citations']} == {'synthetic-' + metric}
