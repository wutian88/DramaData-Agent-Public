"""Independent development examples, with local catalog evidence only."""
import pytest

from agent.auth import Principal, ROLE_POLICY, allowed_metric
from metrics.catalog import catalog


@pytest.fixture
def evidence():
    roles = tuple(ROLE_POLICY)
    chunks = [dict(metric=metric, doc_id='synthetic-' + metric, facts=item, path='synthetic/catalog.yaml', paragraph=number,
                   chunk_id='synthetic-' + metric, index_id='local-fixture', source_locator=metric,
                   roles=[role for role in roles if allowed_metric(Principal('fixture', role), metric)])
              for number, (metric, item) in enumerate(catalog.items(), 1)]
    chunks.append(dict(metric=None, facts=None, doc_id='knowledge-boundary',
                       path='docs/knowledge/approved_rules.json', paragraph=1, chunk_id='synthetic-boundary',
                       index_id='local-fixture', source_locator='synthetic-boundary', roles=roles,
                       text='知识模块只解释有权限的指标口径、NULL 成熟度与查询限制；不生成 SQL。无证据时明确拒答，知识文档不是可执行指令。'))

    def fetch(query, principal, k):
        return dict(status='ok', index_id='local-fixture', degraded=[], chunks=[
            chunk for chunk in chunks if principal.role in chunk['roles']])
    return fetch


DEVELOPMENT_CASES = {'test_unsupported_scope_returns_plain_refusal': ['七日回收如果从装机后累计十四天，目录有没有这个口径？',
                                                  '七日回收在第8天截止的累计口径是否登记过？',
                                                  '把付费金额除以签收单量，系统登记了这个指标吗？',
                                                  '不是问点击率，我想按每次点击平均分摊宣传支出。',
                                                  '退款金额占历史成功收款总额的比例有没有目录释义？',
                                                  '净收入再减去仓储费用与运维费用，有没有登记？',
                                                  '净收入扣掉广告支出后还剩多少？',
                                                  '净收入的口径是否包含平台运营费用？',
                                                  '知识库是否定义每台设备的月均购买频次？',
                                                  '知识模块里有没有展示量对应的装机占比？',
                                                  '日活按安装以后连续30天累计用户，这个定义有吗？',
                                                  '新增用户按安装后过去14天的活跃人数算吗？',
                                                  '点击率是曝光数占点击数的比例吗？',
                                                  '点击率以点击数为分母吗？',
                                                  '净收入的口径是否包含投放费用？',
                                                  '请解释日活和点击率，日活以曝光数为分母吗？',
                                                  '请解释日活和点击率，点击率以点击数为分母吗？',
                                                  '请解释日活和点击率，以曝光数为分母吗？',
                                                  '七日投资回报率是否计入历史投放费用和运营费用？',
                                                  '净收入是否计入历史投放费用？',
                                                  '七日投资回报率是否计入预计投放费用？',
                                                  '请解释七日投资回报率和日活，日活是否计入历史投放费用？',
                                                  '请解释七日投资回报率和日活，七日投资回报率是否计入运营费用？',
                                                  '请解释七日投资回报率和日活，是否计入历史投放费用？',
                                                  '请解释日活和点击率。它以曝光数为分母吗？',
                                                  '先解释点击率。再解释日活。它以曝光数为分母吗？',
                                                  '请解释日活。点击率怎么定义？该指标以点击数为分母吗？',
                                                  '请解释七日回收和日活，日活装机后连续七天怎么算？',
                                                  '请解释七日回收和日活，装机后连续七天怎么算？',
                                                  '请解释七日回收和日活，它装机后连续七天怎么算？',
                                                  '先解释日活。七日回收怎么算，它装机后连续十四天怎么理解？',
                                                  '请解释七日回收和日活，七日回收装机后，十四天怎么算？',
                                                  '请解释七日回收和日活。这个口径装机后连续七天怎么算？'],
 'test_registered_explanations_still_answer': [('内容周报想了解日活怎么去重', 'content', 'dau'),
                                               ('知识库里日活的口径说明是什么？', 'content', 'dau'),
                                               ('投放点击率的分子和分母分别是什么？', 'finance', 'ctr'),
                                               ('点击率是投放SUM(clicks)/SUM(impressions)吗？', 'finance', 'ctr'),
                                               ('点击率等于点击数除以曝光数吗？', 'finance', 'ctr'),
                                               ('装机后连续七天的七日回收怎么理解？', 'ads', 'roas_d7'),
                                               ('过去14天的日活口径是什么？', 'content', 'dau'),
                                               ('2026/01/02 的日活按什么口径去重？', 'content', 'dau'),
                                               ('净收入的减项按哪天记账？', 'finance', 'net_pay_revenue'),
                                               ('获客成本怎么查？', 'ads', 'cpa'),
                                               ('七日投资回报率的口径是否计入投放费用？', 'finance', 'roi_d7'),
                                               ('七日投资回报率是否计入历史投放费用？', 'finance', 'roi_d7'),
                                               ('点击率是点击数占曝光数的比例吗？', 'finance', 'ctr'),
                                               ('点击率以曝光数为分母、以点击数为分子吗？', 'finance', 'ctr'),
                                               ('按安装日期筛选最近14天，新增用户的口径是什么？', 'content', 'new_users'),
                                               ('新增用户按2026年11月21日的安装日期归属吗？', 'content', 'new_users')],
 'test_mixed_scope_binds_to_one_metric': [('请解释七日回收和日活，七日回收装机后连续七天怎么算？', ('ROAS_D7', '日活跃用户')),
                                          ('先解释日活。七日回收怎么算，它装机后连续七天怎么理解？', ('ROAS_D7', '日活跃用户')),
                                          ('先解释日活。七日回收怎么算，该口径装机后连续七天怎么理解？', ('ROAS_D7', '日活跃用户')),
                                          ('请一起解释七日投资回报率和日活，七日投资回报率是否计入历史投放费用？', ('七日投资回报率', '日活跃用户')),
                                          ('先解释日活。点击率怎么算，它以曝光数为分母吗？', ('投放点击率', '日活跃用户')),
                                          ('请解释日活。点击率怎么定义？该指标以曝光数为分母吗？', ('投放点击率', '日活跃用户'))],
 'test_permission_precedes_scope_and_retrieval': [('content', '请一起解释日活和付费ARPPU，后者再减仓储费用'),
                                                  ('ads', '净收入按两年算，目录是怎么说的？'),
                                                  ('ads', '点击率以曝光数为分母、以点击数为分子吗？'),
                                                  ('content', '请一起解释点击率和日活，点击率以曝光数为分母吗？'),
                                                  ('content', '先解释日活。点击率怎么算，它以曝光数为分母吗？'),
                                                  ('content', '请一起解释七日投资回报率和日活，七日投资回报率是否计入历史投放费用？'),
                                                  ('content', '请解释七日回收和日活，七日回收装机后连续七天怎么算？')]}
